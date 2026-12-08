"""Historical corroboration only. No current eligibility or outcome authority."""

import sqlite3
from datetime import datetime
from decimal import InvalidOperation

from expense_approval import _revision_admission_replay as replay
from expense_approval import _semantic_prerequisite_reader as prerequisites
from expense_approval import initial_admission as initial
from expense_approval import revision_context as contexts
from expense_approval._historical_j1_reader import _read_evidence
from expense_approval._semantic_execution_codec import _object, _validate_interpretation
from expense_approval._semantic_prerequisite_eligibility import _retry_link
from expense_approval._semantic_prerequisite_retry import _read_retry_witness
from expense_approval.allowance_policy import assess_allowance
from expense_approval.database import validate_schema
from expense_approval.evaluation_store import (
    _normalize_timestamp,
    _validate_stored_evaluation,
)
from expense_approval.revision_admission import RevisionCounters, RevisionOutcome
from expense_approval.semantic_execution import (
    ExecutionProvenanceLookup,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
    decode_execution_admission,
    decode_execution_capture,
)
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus as Status,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteAdmissionReference,
    PrerequisiteReason,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    UnsupportedClaimEvidence,
    _validate_identifier,
)
from expense_approval.settings import Settings


def _one(connection, sql, parameters):
    return initial._one(connection, sql, parameters)


def _stamp(text):
    if type(text) is not str:
        raise ValueError("Historical instant requires text.")
    result = datetime.fromisoformat(text)
    return datetime.fromisoformat(_normalize_timestamp(result, "Historical instant"))


class _Checks:
    """Keep checking supported siblings after unsupported required material."""

    def __init__(self):
        self.unsupported = False

    def __call__(self, operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (UnsupportedExecutionProvenance, UnsupportedClaimEvidence):
            self.unsupported = True
            return None


def _context_event(connection, event_id, checks):
    event = _one(connection, "SELECT * FROM claim_events WHERE event_id=?", (event_id,))
    if event is None or event["event_kind"] not in contexts._CONTEXT_EVENTS:
        raise ValueError("Missing required context event.")
    from expense_approval._application_origin import check_context_dependency

    check_context_dependency(
        connection, event, _object(event["details_json"]).get("context_after")
    )
    value = checks(
        prerequisites._supported_context,
        _object(event["details_json"]).get("context_after"),
    )
    if value is not None:
        _, actual = contexts._event_context(connection, event_id)
        if actual != value:
            raise ValueError("Context event contradicts its envelope.")
    return event, value


def _saved_context(connection, reference, checks):
    """Opaque current envelopes cannot hide known saved obligation associations."""
    event, _ = _context_event(connection, reference.event_id, checks)
    value = reference.context
    obligations = [
        value.obligation,
        value.consumption.obligation if value.consumption else None,
    ]
    for obligation in obligations:
        if obligation is None:
            continue
        origin, _ = _context_event(connection, obligation.origin_event_id, checks)
        anchor = obligation.origin_anchor
        if (
            origin["claim_id"] != anchor.claim_id
            or origin["revision_id"] != anchor.revision_id
            or origin["evidence_version"] != anchor.evidence_version
            or origin["to_status"] != anchor.status
        ):
            raise ValueError(
                "Obligation origin coordinates contradict saved provenance."
            )
    contexts._verify_context_record(
        connection,
        event,
        value,
        set(),
        {},
        root=value.previous_context_event_id is None,
        read_fields=prerequisites._context_fields,
        event_reader=lambda c, key: _context_event(c, key, checks),
        check=checks,
    )


def _historical_context(connection, event_id, checks):
    chain, seen = [], set()
    current = event_id
    while current is not None:
        if current in seen:
            raise ValueError("Cyclic historical context.")
        seen.add(current)
        event = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (current,)
        )
        if event is None or event["event_kind"] not in contexts._CONTEXT_EVENTS:
            raise ValueError("Missing historical context association.")
        envelope = _object(event["details_json"]).get("context_after")
        from expense_approval._application_origin import check_context_dependency

        check_context_dependency(connection, event, envelope)
        context = checks(prerequisites._supported_context, envelope)
        if context is None:
            return None
        # The existing event reader corroborates the event/accepted anchor.
        _, actual = contexts._event_context(connection, current)
        if actual != context:
            raise ValueError("Historical context snapshot disagrees.")
        chain.append((event, context))
        current = context.previous_context_event_id
    bound = chain[0][1].state.anchor
    inventory = {}
    for event in prerequisites._rows(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind IN (?,?,?)",
        (bound.claim_id, *contexts._CONTEXT_EVENTS),
    ):
        envelope = _object(event["details_json"]).get("context_after")
        # A supported later anchor is outside this historical chain's scope.
        if (
            type(envelope) is dict
            and envelope.get("format") == "revision-admission-context"
            and envelope.get("version") == 1
        ):
            # The recognized v1 anchor supplies the historical scope coordinate.
            # Do not construct/validate an independently identifiable later
            # context merely to discover that it is outside this saved boundary.
            raw_anchor = envelope.get("anchor")
            if (
                type(envelope.get("version")) is int
                and type(raw_anchor) is dict
                and type(raw_anchor.get("state_version")) is int
                and raw_anchor["state_version"] > bound.state_version
            ):
                continue
            other = contexts._context(envelope)
            if other.state.anchor.state_version <= bound.state_version:
                inventory[event["event_id"]] = other
        elif event["event_id"] in seen:
            checks(prerequisites._supported_context, envelope)
    ordered = sorted(
        inventory, key=lambda key: inventory[key].state.anchor.state_version
    )
    if ordered != [event["event_id"] for event, _ in reversed(chain)]:
        raise ValueError("Historical predecessor skips recognized context.")
    consumed, origins = set(), {}
    for index in range(len(chain) - 1, -1, -1):
        event, context = chain[index]
        if index < len(chain) - 1:
            contexts._verify_transition(
                connection,
                event,
                context,
                chain[index + 1][1],
                read_fields=prerequisites._context_fields,
                check=checks,
            )
        contexts._verify_context_record(
            connection,
            event,
            context,
            consumed,
            origins,
            root=index == len(chain) - 1,
            read_fields=prerequisites._context_fields,
            check=checks,
        )
    return chain[0][1]


def _evidence(connection, anchor):
    row = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (anchor.claim_id, anchor.evidence_version),
    )
    if (
        row is None
        or row["revision_id"] != anchor.revision_id
        or row["disposition"] != "ACCEPTED"
    ):
        raise ValueError("Missing or contradictory execution evidence.")
    return row


def _admission_reference(connection, admission, checks):
    assessment = admission.assessment
    target = assessment.target_anchor
    creators = prerequisites._rows(
        connection,
        "SELECT * FROM claim_events WHERE event_kind IN ('INITIAL_CLAIM_ADMITTED','CLAIM_REVISION_ADMITTED') "
        "AND (revision_id=? OR (claim_id=? AND evidence_version=?))",
        (target.revision_id, target.claim_id, target.evidence_version),
    )
    if len(creators) != 1:
        raise ValueError("Execution evidence has no unique admission creator.")
    event = creators[0]
    if (
        event["event_id"] != assessment.admission.event_id
        or event["claim_id"] != target.claim_id
        or event["revision_id"] != target.revision_id
        or event["evidence_version"] != target.evidence_version
        or event["evaluation_id"] is not None
    ):
        raise ValueError("Execution admission creator association differs.")
    receipt = _object(event["details_json"])
    name = (
        "initial-admission-receipt"
        if event["event_kind"] == "INITIAL_CLAIM_ADMITTED"
        else "revision-admission-receipt"
    )
    if receipt.get("format") != name or (
        type(receipt.get("version")) is int and receipt["version"] != 1
    ):
        checks.unsupported = True
        return
    if type(receipt.get("version")) is not int:
        raise ValueError("Invalid receipt version.")
    if name == "initial-admission-receipt":
        result, _, _ = initial._corroborate_initial_receipt(connection, event)
        if result.outcome is not initial.AdmissionOutcome.ADMITTED:
            raise ValueError("Execution references rejected admission.")
        reference = PrerequisiteAdmissionReference(
            event["event_id"],
            "INITIAL_ADMISSION",
            EvidenceAnchor(
                result.claim_id,
                result.revision_id,
                result.evidence_version_after,
                result.status_after,
                result.state_version_after,
            ),
            result.submitted_at,
            result.original_submission_date,
            RevisionCounters(*result.counters),
        )
    else:
        receipt, result, _ = replay._corroborate_revision_receipt(
            connection,
            event,
            verify_history=lambda c, key: _historical_context(c, key, checks),
            check=checks,
            read_context=prerequisites._supported_context,
            check_capture=prerequisites._supported_capture,
            check_projections=prerequisites._supported_projections,
        )
        if result.outcome is not RevisionOutcome.ADMITTED:
            raise ValueError("Execution references rejected revision.")
        reference = PrerequisiteAdmissionReference(
            event["event_id"],
            result.action.value,
            result.after.anchor,
            replay._stamp(receipt["original_submission"]["submitted_at"]),
            initial._date_text(receipt["original_submission"]["business_date"]),
            result.after.counters,
        )
        if (
            tuple(receipt["identity_after"][name] for name in replay._IDENTITY)
            != admission.evidence.identity
        ):
            raise ValueError("Admitted identity contradicts historical projection.")
    if reference != assessment.admission:
        raise ValueError("Execution admission snapshot differs from receipt.")


def _admission_details(connection, admission, checks):
    a, e = admission.assessment, admission.evidence
    target = a.target_anchor
    row = _evidence(connection, target)
    if (
        row["invoice_date"] != e.invoice_date.isoformat()
        or row["reimbursement_category"] != e.category.value
        or initial._money_text(row["invoice_item_amount"]) != e.invoice_item_amount
        or initial._money_text(row["requested_reimbursement"])
        != e.requested_reimbursement
    ):
        raise ValueError("Execution projections differ from accepted evidence.")
    checks(
        prerequisites._supported_projections,
        row,
        dict(zip(replay._IDENTITY, e.identity, strict=True)),
    )
    available = {}
    try:
        available = prerequisites._context_fields(
            connection, target, {"invoice_item_name", "employee_justification"}
        )
    except contexts._UnsupportedContextFields as error:
        checks.unsupported = True
        available = dict(error.supported_fields)
    except UnsupportedClaimEvidence:
        checks.unsupported = True
    for name, value in a.request.state:
        if name in available and value != available[name]:
            raise ValueError("Execution request contradicts captured semantic text.")
    if a.allowance != assess_allowance(
        e.category, e.invoice_date, e.requested_reimbursement, a.allowance.consumed
    ):
        raise ValueError("Execution allowance period or arithmetic differs.")
    checks(_admission_reference, connection, admission, checks)
    for identifier in (*a.examined_admission_event_ids, *a.examined_context_event_ids):
        event = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (identifier,)
        )
        if event is None or event["claim_id"] != target.claim_id:
            raise ValueError("Examined execution history association is missing.")
        if identifier in a.examined_context_event_ids:
            from expense_approval._application_origin import check_context_dependency

            check_context_dependency(
                connection, event, _object(event["details_json"]).get("context_after")
            )
    if a.context is not None:
        event = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (a.context.event_id,),
        )
        if (
            event is None
            or event["claim_id"] != target.claim_id
            or event["revision_id"] != target.revision_id
            or event["evidence_version"] != target.evidence_version
            or event["to_status"] != target.status
        ):
            raise ValueError("Execution context event contradicts saved anchor.")
        _saved_context(connection, a.context, checks)
        actual = checks(_historical_context, connection, a.context.event_id, checks)
        if actual is not None and actual != a.context.context:
            raise ValueError("Execution context snapshot differs from history.")
    if a.retry is not None:
        state = a.context.context.state if a.context else None
        current = prerequisites._CurrentPrerequisiteEvidence(
            target,
            state.reason_code if state else None,
            state.counters if state else a.admission.counters,
            state.question_event_id if state else None,
            e.identity,
            e.original_submitted_at,
            e.original_submission_date,
            e.invoice_date,
            e.category,
            e.invoice_item_amount,
            e.requested_reimbursement,
            available.get("invoice_item_name"),
            available.get("employee_justification"),
            row["raw_evidence_json"],
        )
        settings = Settings(
            jev_min_confidence=float(a.min_confidence),
            jev_min_probability_margin=float(a.min_probability_margin),
        )
        witness = _read_retry_witness(
            connection,
            current=current,
            question_kind=a.question_kind,
            evaluation_id=a.retry_evaluation_id,
            settings=settings,
        )
        if witness.reason is not None:
            if witness.reason.value.endswith(("UNSUPPORTED", "UNPROVEN")):
                checks.unsupported = True
            else:
                raise ValueError("Recorded retry witness is not a technical failure.")
        if witness.reference is not None and witness.reference != a.retry:
            raise ValueError("Retry reference differs from its witness.")
        snapshot = prerequisites._PrerequisiteSnapshot(
            current,
            a.admission,
            a.context,
            a.examined_admission_event_ids,
            a.examined_context_event_ids,
            None,
            None,
            None,
        )
        reason = _retry_link(connection, snapshot, witness, settings)
        if reason is PrerequisiteReason.RETRY_CONTEXT_UNPROVEN:
            # M13's descriptive assessor cannot prove a required affirmative
            # failure link. This persisted *eligible* admission asserts it was
            # established: known absence/different linkage is contradictory,
            # whereas an opaque required context/request remains unsupported.
            if a.context is None:
                raise ValueError("Eligible retry is missing its required context.")
            event = _one(
                connection,
                "SELECT * FROM claim_events WHERE event_id=?",
                (a.context.event_id,),
            )
            if (
                event is None
                or event["event_kind"] != contexts.CONTEXT_ESTABLISHED
                or event["evaluation_id"] != a.retry_evaluation_id
            ):
                raise ValueError(
                    "Eligible retry contradicts required named failure linkage."
                )
            actual = checks(
                prerequisites._supported_context,
                _object(event["details_json"]).get("context_after"),
            )
            if actual is not None and actual.state.reason_code != "TECHNICAL_FAILURE":
                raise ValueError(
                    "Eligible retry has no affirmative failure transition."
                )
            if actual is not None and witness.reason is None:
                raise ValueError(
                    "Eligible retry contradicts supported failure linkage."
                )
            checks.unsupported = True
        elif reason is not None:
            raise RuntimeError("Unexpected retry linkage result.")


def _read_execution(connection, *, evaluation_id):
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Provenance reading requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "Provenance reading requires standard text and a caller transaction."
        )
    _validate_identifier(evaluation_id)
    version = validate_schema(connection)
    try:
        return _read_record(connection, evaluation_id, version, set())
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        if isinstance(
            error, (MalformedExecutionProvenance, UnsupportedExecutionProvenance)
        ):
            raise
        raise MalformedExecutionProvenance(
            "Malformed or contradictory execution history."
        ) from None


def _read_record(connection, evaluation_id, version, seen):
    from expense_approval._application_origin import execution_frame

    with execution_frame(connection, evaluation_id):
        return _read_record_bounded(connection, evaluation_id, version, seen)


def _read_record_bounded(connection, evaluation_id, version, seen):
    if evaluation_id in seen:
        raise ValueError("Cyclic execution dependencies.")
    seen = seen | {evaluation_id}
    evaluation = _one(
        connection, "SELECT * FROM evaluations WHERE evaluation_id=?", (evaluation_id,)
    )
    if evaluation is None:
        if len(seen) == 1:
            raise LookupError("Evaluation does not exist.")
        raise ValueError("Missing required execution dependency.")
    from expense_approval._application_origin import check_execution_dependency

    check_execution_dependency(connection, evaluation)
    _validate_stored_evaluation(evaluation)
    if version == 1:
        return ExecutionProvenanceLookup(evaluation_id, Status.ABSENT)
    stored = _one(
        connection,
        "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
        (evaluation_id,),
    )
    captured = _one(
        connection,
        "SELECT * FROM semantic_execution_captures WHERE evaluation_id=?",
        (evaluation_id,),
    )
    if stored is None:
        if captured is not None:
            raise ValueError("Capture has no execution admission.")
        return ExecutionProvenanceLookup(evaluation_id, Status.ABSENT)
    checks = _Checks()
    # SQL columns remain independently checkable even for opaque documents.
    target = EvidenceAnchor(
        stored["claim_id"],
        stored["revision_id"],
        stored["evidence_version"],
        stored["expected_status"],
        stored["expected_state_version"],
    )
    _evidence(connection, target)
    if (
        target.claim_id != evaluation["claim_id"]
        or target.evidence_version != evaluation["evidence_version"]
        or target.status != evaluation["expected_status"]
        or target.state_version != evaluation["expected_state_version"]
        or _stamp(stored["admitted_at"]) != _stamp(evaluation["started_at"])
        or evaluation["question_kind"] not in ("J1", "J2")
    ):
        raise ValueError("Evaluation and execution admission coordinates differ.")
    admitted_at = _stamp(stored["admitted_at"])
    if evaluation["write_disposition"] not in (None, "STALE"):
        raise ValueError("Execution admission has an impossible disposition.")
    if (evaluation["question_kind"] == "J2") != (
        stored["selected_j1_evaluation_id"] is not None
    ):
        raise ValueError("Execution admission has an impossible J1 association.")
    if (
        evaluation["completed_at"] is not None
        and _stamp(evaluation["completed_at"]) < admitted_at
    ):
        raise ValueError("Completion precedes execution admission.")
    dependencies = {}
    for name in ("selected_j1_evaluation_id", "retry_evaluation_id"):
        identifier = stored[name]
        if identifier is None:
            continue
        _validate_identifier(identifier)
        witness = _one(
            connection, "SELECT * FROM evaluations WHERE evaluation_id=?", (identifier,)
        )
        if (
            witness is None
            or witness["claim_id"] != target.claim_id
            or witness["completed_at"] is None
        ):
            raise ValueError("Execution witness is absent or unfinished.")
        _validate_stored_evaluation(witness)
        if _stamp(witness["completed_at"]) > admitted_at:
            raise ValueError(
                "Execution admission precedes its required witness completion."
            )
        dependencies[name] = witness
        if witness["expected_status"] not in (
            None,
            "NEED_INFO",
            "HUMAN_REVIEW",
        ) or witness["write_disposition"] in ("STALE", "DIAGNOSTIC"):
            raise ValueError("Execution witness has an ineligible role.")
        if name == "retry_evaluation_id" and (
            identifier == evaluation_id
            or witness["question_kind"] != evaluation["question_kind"]
            or witness["evidence_version"] != target.evidence_version
            or witness["expected_state_version"] > target.state_version
        ):
            raise ValueError("Named retry coordinates contradict admission.")
        if name == "selected_j1_evaluation_id":
            if evaluation["question_kind"] != "J2" or witness["question_kind"] != "J1":
                raise ValueError("Selected J1 has the wrong role.")
            if witness["error_json"] is not None:
                raise ValueError("Selected J1 recorded a technical failure.")
            source = _read_record(connection, identifier, version, seen)
            if source.status is Status.UNSUPPORTED:
                checks.unsupported = True
            elif (
                source.status is not Status.CAPTURED
                or source.capture.failure_code is not None
                or source.capture.disposition is not None
            ):
                raise ValueError("Selected J1 has no successful guarded capture.")
    admission = checks(decode_execution_admission, stored["admission_json"])
    capture = (
        checks(decode_execution_capture, captured["capture_json"]) if captured else None
    )
    if captured is not None:
        if (
            captured["claim_id"] != target.claim_id
            or evaluation["completed_at"] is None
            or _stamp(captured["completed_at"]) != _stamp(evaluation["completed_at"])
        ):
            raise ValueError("Capture row contradicts evaluation completion.")
    if admission is not None:
        a = admission.assessment
        if (
            admission.evaluation_id != evaluation_id
            or admission.evaluation_run_id != evaluation["evaluation_run_id"]
            or a.target_anchor != target
            or admission.admitted_at != admitted_at
            or a.request.input_snapshot_json != evaluation["input_snapshot_json"]
            or a.question_kind != evaluation["question_kind"]
            or a.request.question_revision != evaluation["question_revision"]
            or a.request.model_version != evaluation["model_version"]
            or admission.selected_j1_evaluation_id
            != stored["selected_j1_evaluation_id"]
            or a.retry_evaluation_id != stored["retry_evaluation_id"]
        ):
            raise ValueError(
                "Execution document contradicts immutable evaluation metadata."
            )
        _admission_details(connection, admission, checks)
        if a.historical_j1 is not None:
            h = a.historical_j1
            source = dependencies["selected_j1_evaluation_id"]
            if source["response_json"] != h.interpreted_result.response_json:
                raise ValueError("Selected J1 response differs from saved resolution.")
            interval = tuple(
                _read_evidence(connection, target.claim_id, ref.evidence_version)
                for ref in h.evidence_interval
            )
            if tuple(item.reference for item in interval) != h.evidence_interval:
                raise ValueError("Selected J1 evidence interval differs.")
            if (
                len({item.item_name for item in interval if item.item_name is not None})
                > 1
                or len({item.selected_category for item in interval}) > 1
                or any(
                    item.action_kind
                    in {
                        "UNCERTAIN_ITEM_RESPONSE",
                        "RELIABLE_ITEM_RESPONSE",
                        "CATEGORY_RESPONSE",
                    }
                    for item in interval[1:]
                )
            ):
                raise ValueError(
                    "Saved J1 crosses an input change or response barrier."
                )
            if any(not item.supported for item in interval):
                checks.unsupported = True
            source_anchor = h.source_anchor
            source_row = _evidence(connection, source_anchor)
            if (
                source["evidence_version"] != source_anchor.evidence_version
                or source["expected_state_version"] != source_anchor.state_version
                or source["expected_status"] != source_anchor.status
                or source_row["revision_id"] != source_anchor.revision_id
                or source["input_snapshot_json"]
                != h.interpreted_result.request.input_snapshot_json
            ):
                raise ValueError("Selected J1 source anchor or request differs.")
    if capture is not None:
        if (
            capture.evaluation_id != evaluation_id
            or capture.claim_id != target.claim_id
            or capture.completed_at != _stamp(captured["completed_at"])
            or capture.response_json != evaluation["response_json"]
            or capture.failure_code
            != (
                None
                if evaluation["error_json"] is None
                else _object(evaluation["error_json"])["code"]
            )
            or capture.disposition != evaluation["write_disposition"]
        ):
            raise ValueError("Capture document contradicts evaluation result.")
        observed = capture.observed_anchor
        _evidence(connection, observed)
        if (
            observed.evidence_version < target.evidence_version
            or observed.state_version < target.state_version
        ):
            raise ValueError("Completion observation precedes admission coordinates.")
        expected = None if observed == target else "STALE"
        if capture.disposition != expected:
            raise ValueError("Capture disposition contradicts observed anchor.")
        if capture.completed_at < admitted_at:
            raise ValueError("Capture precedes admission.")
        if admission is not None:
            checks(_validate_interpretation, capture, admission)
    if checks.unsupported:
        return ExecutionProvenanceLookup(evaluation_id, Status.UNSUPPORTED)
    status = (
        Status.CAPTURED
        if capture
        else Status.COMPLETED_UNATTESTED
        if evaluation["completed_at"]
        else Status.ADMITTED_ONLY
    )
    return ExecutionProvenanceLookup(evaluation_id, status, admission, capture)
