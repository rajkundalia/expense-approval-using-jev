"""Read/corroborate prerequisite facts only; no eligibility or retry decisions."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from expense_approval import _revision_admission_replay as replay
from expense_approval import initial_admission as initial
from expense_approval import revision_context as contexts
from expense_approval._historical_j1_reader import _json_object
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.claim_store import get_claim
from expense_approval.clock import business_date
from expense_approval.revision_admission import (
    COUNTER_NAMES,
    RevisionCounters,
    RevisionOutcome,
    RevisionState,
)
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteAdmissionReference,
    PrerequisiteAnchorConflict,
    PrerequisiteContextReference,
    PrerequisiteReason,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    MalformedClaimEvidence,
    UnsupportedClaimEvidence,
    _acquire_current_evidence,
    _extract_required_text,
    _validate_identifier,
)

_ADMISSION_EVENTS = (
    "INITIAL_CLAIM_ADMITTED",
    "INITIAL_CLAIM_RESTRICTED",
    contexts.REVISION_ADMITTED,
    contexts.REVISION_RESTRICTED,
    "CLAIM_REVISION_ADMISSION_REJECTED",
)


@dataclass(frozen=True, slots=True, repr=False)
class _CurrentPrerequisiteEvidence:
    anchor: EvidenceAnchor
    reason_code: str | None
    counters: RevisionCounters
    question_event_id: str | None
    identity: tuple[str, str, str, str]
    original_submitted_at: datetime
    original_submission_date: date
    invoice_date: date
    selected_category: ReimbursementCategory
    invoice_item_amount: Decimal
    requested_reimbursement: Decimal
    item_name: str | None
    justification: str | None
    raw_evidence_json: str

    @property
    def supported(self) -> bool:
        return self.item_name is not None and self.justification is not None


@dataclass(frozen=True, slots=True, repr=False)
class _PrerequisiteSnapshot:
    current: _CurrentPrerequisiteEvidence
    admission: PrerequisiteAdmissionReference | None
    context: PrerequisiteContextReference | None
    examined_admission_event_ids: tuple[str, ...]
    examined_context_event_ids: tuple[str, ...]
    admission_reason: PrerequisiteReason | None
    evidence_reason: PrerequisiteReason | None
    context_reason: PrerequisiteReason | None


def _rows(connection, sql, parameters):
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, parameters).fetchall()


def _capture_supported(text: str) -> bool:
    envelope = _json_object(text)
    if envelope.get("format") != "raw-evidence":
        return False
    initial._members(envelope, ("format", "version", "value"))
    if type(envelope["version"]) is not int:
        raise ValueError("Invalid capture version.")
    if envelope["version"] != 1:
        return False
    initial._capture(text, initial=True)
    return True


def _current_evidence(connection, target, acquired):
    claim = get_claim(connection, target.claim_id)
    counters = RevisionCounters(*(claim[name] for name in COUNTER_NAMES))
    if claim["reason_code"] is not None:
        _validate_identifier(claim["reason_code"])
    if claim["outstanding_question_event_id"] is not None:
        _validate_identifier(claim["outstanding_question_event_id"])
        question = initial._one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (claim["outstanding_question_event_id"],),
        )
        if question is None or question["claim_id"] != target.claim_id:
            raise ValueError("Current question pointer has no owning event.")
    identity = tuple(claim[name] for name in replay._IDENTITY)
    replay._identity(dict(zip(replay._IDENTITY, identity, strict=True)))
    submitted = replay._stamp(claim["submitted_at"])
    original_date = initial._date_text(claim["original_submission_date"])
    if business_date(lambda: submitted) != original_date:
        raise ValueError("Original submission date contradicts its instant.")
    origin_rows = _rows(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=1",
        (target.claim_id,),
    )
    stored = _rows(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind='INITIAL_CLAIM_STORED'",
        (target.claim_id,),
    )
    if len(origin_rows) != 1 or len(stored) != 1:
        raise ValueError("Missing or duplicate original storage provenance.")
    origin, event = origin_rows[0], stored[0]
    if (
        origin["action_kind"] != "INITIAL"
        or origin["disposition"] != "ACCEPTED"
        or origin["submitted_at"] != claim["submitted_at"]
        or event["revision_id"] != origin["revision_id"]
        or event["evidence_version"] != 1
        or event["occurred_at"] != claim["submitted_at"]
        or event["from_status"] is not None
        or event["to_status"] is not None
        or event["evaluation_id"] is not None
    ):
        raise ValueError("Original storage associations contradict submission.")
    initial._members(initial._strict_json(event["details_json"]), ("state_version",))
    initial._integer(initial._strict_json(event["details_json"])["state_version"], 1)
    revision = initial._one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (target.revision_id,),
    )
    invoice = initial._date_text(revision["invoice_date"])
    amount, requested = (
        initial._money_text(revision[name])
        for name in ("invoice_item_amount", "requested_reimbursement")
    )
    if not 0 < requested <= amount:
        raise ValueError("Impossible accepted financial projections.")
    item = justification = None
    if _capture_supported(acquired.raw_evidence_json):
        replay._projections(
            revision, dict(zip(replay._IDENTITY, identity, strict=True))
        )
        nodes = replay._captured_fields(acquired.raw_evidence_json)
        entries = initial._strict_json(acquired.raw_evidence_json)["value"]["entries"]
        opaque_keys = any(type(name) is not str for name, _ in entries)
        texts = {}
        # Inspect both fields even if one is unsupported.
        for name in ("invoice_item_name", "employee_justification"):
            if name not in nodes:
                if not opaque_keys:
                    raise ValueError("Missing accepted required semantic field.")
                texts[name] = None
            else:
                try:
                    texts[name] = _extract_required_text(nodes[name], name=name)
                except UnsupportedClaimEvidence:
                    texts[name] = None
        item, justification = texts.values()
    return _CurrentPrerequisiteEvidence(
        target,
        claim["reason_code"],
        counters,
        claim["outstanding_question_event_id"],
        identity,
        submitted,
        original_date,
        invoice,
        acquired.selected_category,
        amount,
        requested,
        item,
        justification,
        acquired.raw_evidence_json,
    )


def _context_fields(connection, anchor, names):
    """Equivalent supported field facts without legacy parser exception wrapping."""
    revision = contexts._accepted_revision(connection, anchor)
    if not _capture_supported(revision["raw_evidence_json"]):
        raise UnsupportedClaimEvidence("Unsupported context evidence capture.")
    replay._projections(revision, None)
    nodes = replay._captured_fields(revision["raw_evidence_json"])
    values = {}
    unsupported = set()
    for name in sorted(names):
        if name not in nodes:
            unsupported.add(name)
            continue
        try:
            if name == "invoice_item_amount":
                if nodes[name]["type"] == "incomplete":
                    raise UnsupportedClaimEvidence("Incomplete context amount.")
                from expense_approval.validation import parse_money

                values[name] = parse_money(replay._scalar(nodes[name]))
            else:
                values[name] = _extract_required_text(nodes[name], name=name)
        except UnsupportedClaimEvidence:
            unsupported.add(name)
    if unsupported:
        raise contexts._UnsupportedContextFields(values, unsupported)
    return values


def _context_history(connection, event_id):
    # The strict legacy verifier keeps its existing unsupported-format boundary.
    # The prerequisite path first distinguishes unknown envelopes explicitly;
    # independent known-record checks run over the inventory in _read_contexts.
    event = initial._one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (event_id,)
    )
    if event is None or event["event_kind"] not in contexts._CONTEXT_EVENTS:
        raise ValueError("Missing required recognized context reference.")
    for candidate in _rows(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind IN (?,?,?)",
        (event["claim_id"], *contexts._CONTEXT_EVENTS),
    ):
        details = _json_object(candidate["details_json"])
        if "context_after" not in details:
            raise ValueError("Missing required context envelope.")
        envelope = details["context_after"]
        target_envelope = _json_object(event["details_json"]).get("context_after", {})
        target_coordinates = (
            target_envelope.get("anchor") if type(target_envelope) is dict else None
        )
        candidate_coordinates = (
            envelope.get("anchor") if type(envelope) is dict else None
        )
        target_version = (
            target_coordinates.get("state_version")
            if type(target_coordinates) is dict
            else None
        )
        candidate_version = (
            candidate_coordinates.get("state_version")
            if type(candidate_coordinates) is dict
            else None
        )
        if (
            type(target_version) is int
            and type(candidate_version) is int
            and candidate_version > target_version
        ):
            continue
        _supported_context(envelope)
    return contexts._verify_history(connection, event_id, read_fields=_context_fields)


class _DeferredChecks:
    """Defer only explicitly unsupported dependencies, never validation failures."""

    def __init__(self):
        self.unsupported = False

    def __call__(self, operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except UnsupportedClaimEvidence:
            self.unsupported = True
            return None


def _supported_capture(text):
    if not _capture_supported(text):
        raise UnsupportedClaimEvidence("Unsupported receipt capture.")
    return initial._capture(text)


def _supported_context(envelope):
    if type(envelope) is not dict:
        raise ValueError("Missing required context envelope.")
    if envelope.get("format") != "revision-admission-context":
        raise UnsupportedClaimEvidence("Unsupported context format.")
    if type(envelope.get("version")) is not int:
        raise ValueError("Invalid context version.")
    if envelope["version"] != 1:
        raise UnsupportedClaimEvidence("Unsupported context version.")
    return contexts._context(envelope)


def _supported_projections(revision, identity):
    # Projection domains remain checkable even when capture grammar is unknown.
    amount = initial._money_text(revision["invoice_item_amount"])
    requested = initial._money_text(revision["requested_reimbursement"])
    if not 0 < requested <= amount:
        raise ValueError("Invalid accepted monetary projections.")
    initial._date_text(revision["invoice_date"])
    ReimbursementCategory(revision["reimbursement_category"])
    if not _capture_supported(revision["raw_evidence_json"]):
        raise UnsupportedClaimEvidence("Unsupported projection capture.")
    replay._projections(revision, identity)


def _receipt_contexts_supported(receipt, result):
    supported = True
    for name, state in (
        ("context_before", result.before),
        ("context_after", result.after),
    ):
        envelope = receipt[name]
        if type(envelope) is not dict:
            raise ValueError(
                "Mutating admission is missing a required context snapshot."
            )
        if envelope.get("format") != "revision-admission-context":
            supported = False
            continue
        if type(envelope.get("version")) is not int:
            raise ValueError("Invalid embedded context version.")
        if envelope["version"] != 1:
            supported = False
            continue
        context = contexts._context(envelope)
        if context.state != state:
            raise ValueError("Embedded context contradicts recorded admission state.")
        if (
            name == "context_after"
            and context.previous_context_event_id != result.context_before_event_id
        ):
            raise ValueError("Embedded successor contradicts predecessor association.")
    return supported


def _read_contexts(connection, current):
    if current.anchor.status in ("PROCESSABLE", "POLICY_RESTRICTION"):
        from expense_approval._pre_execution_allowance_store import terminal_retirement
        from expense_approval.pre_execution_allowance import (
            UnsupportedPreExecutionRestrictionHistory,
        )

        try:
            if terminal_retirement(connection, current.anchor.claim_id):
                return None, None, (), {}
        except UnsupportedPreExecutionRestrictionHistory:
            return None, PrerequisiteReason.CONTEXT_UNPROVEN, (), {}
        from expense_approval._final_processing_history import _terminal_retirement
        from expense_approval.final_processing import UnsupportedFinalProcessingHistory

        try:
            if _terminal_retirement(connection, current.anchor.claim_id):
                return None, None, (), {}
        except UnsupportedFinalProcessingHistory:
            return None, PrerequisiteReason.CONTEXT_UNPROVEN, (), {}
    events = _rows(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind IN (?,?,?) ORDER BY event_id",
        (current.anchor.claim_id, *contexts._CONTEXT_EVENTS),
    )
    supported = {}
    opaque = set()
    for event in events:
        _validate_identifier(event["event_id"])
        details = _json_object(event["details_json"])
        if "context_after" not in details or type(details["context_after"]) is not dict:
            raise ValueError("Recognized context transition lacks an envelope.")
        envelope = details["context_after"]
        if envelope.get("format") != "revision-admission-context":
            opaque.add(event["event_id"])
            continue
        if type(envelope.get("version")) is not int:
            raise ValueError("Invalid recognized context version.")
        if envelope["version"] != 1:
            opaque.add(event["event_id"])
            continue
        _, context = contexts._event_context(connection, event["event_id"])
        supported[event["event_id"]] = context
    versions = [context.state.anchor.state_version for context in supported.values()]
    if len(versions) != len(set(versions)):
        raise ValueError("Ambiguous context transitions.")
    inventory = {
        event["event_id"]: (event, supported.get(event["event_id"])) for event in events
    }
    deferred = _DeferredChecks()
    deferred.unsupported = bool(opaque)
    consumed_contexts, origins = set(), {}

    def event_reader(connection, event_id):
        if event_id not in inventory:
            raise ValueError("Missing required recognized context reference.")
        return inventory[event_id]

    for identifier, context in sorted(
        supported.items(), key=lambda item: item[1].state.anchor.state_version
    ):
        event = inventory[identifier][0]
        previous = context.previous_context_event_id
        if previous is not None:
            _, before = event_reader(connection, previous)
            if before is None:
                deferred(contexts._unsupported_context)
            else:
                if any(
                    before.state.anchor.state_version
                    < other.state.anchor.state_version
                    < context.state.anchor.state_version
                    for other in supported.values()
                ):
                    raise ValueError("Context predecessor bypasses recognized history.")
                contexts._verify_transition(
                    connection,
                    event,
                    context,
                    before,
                    read_fields=_context_fields,
                    check=deferred,
                )
        elif any(
            other.state.anchor.state_version < context.state.anchor.state_version
            for other in supported.values()
        ):
            raise ValueError("Context root bypasses recognized history.")
        contexts._verify_context_record(
            connection,
            event,
            context,
            consumed_contexts,
            origins,
            root=previous is None,
            read_fields=_context_fields,
            event_reader=event_reader,
            check=deferred,
        )
    if not opaque:
        for identifier in supported:
            deferred(_context_history, connection, identifier)
    unsupported = deferred.unsupported
    matches = [
        (identifier, context)
        for identifier, context in supported.items()
        if context.state.anchor.state_version == current.anchor.state_version
    ]
    if len(matches) > 1:
        raise ValueError("Multiple authoritative contexts.")
    actual = RevisionState(
        current.anchor, current.reason_code, current.counters, current.question_event_id
    )
    if matches and matches[0][1].state != actual:
        raise ValueError("Authoritative context contradicts current projections.")
    if unsupported:
        return (
            None,
            PrerequisiteReason.CONTEXT_FORMAT_UNSUPPORTED
            if opaque
            else PrerequisiteReason.CONTEXT_UNPROVEN,
            tuple(event["event_id"] for event in events),
            supported,
        )
    if not matches:
        return (
            None,
            PrerequisiteReason.CONTEXT_UNPROVEN,
            tuple(event["event_id"] for event in events),
            supported,
        )
    identifier, context = matches[0]
    return (
        PrerequisiteContextReference(identifier, context),
        None,
        tuple(event["event_id"] for event in events),
        supported,
    )


def _read_admission(connection, current):
    target = current.anchor
    marks = ",".join("?" for _ in _ADMISSION_EVENTS)
    events = _rows(
        connection,
        f"SELECT * FROM claim_events WHERE event_kind IN ({marks}) AND (revision_id=? OR (claim_id=? AND evidence_version=?)) ORDER BY event_id",
        (
            *_ADMISSION_EVENTS,
            target.revision_id,
            target.claim_id,
            target.evidence_version,
        ),
    )
    creators = []
    references = []
    unsupported = False
    for event in events:
        _validate_identifier(event["event_id"])
        if (
            event["claim_id"] != target.claim_id
            or event["revision_id"] != target.revision_id
            or event["evidence_version"] not in (None, target.evidence_version)
        ):
            raise ValueError("Admission discovery coordinates disagree.")
        creator = event["event_kind"] in (
            "INITIAL_CLAIM_ADMITTED",
            contexts.REVISION_ADMITTED,
        )
        if creator:
            creators.append(event["event_id"])
            if (
                event["evidence_version"] != target.evidence_version
                or event["evaluation_id"] is not None
            ):
                raise ValueError("Impossible admission creator association.")
        receipt = _json_object(event["details_json"])
        initial_kind = event["event_kind"].startswith("INITIAL_")
        expected_format = (
            "initial-admission-receipt"
            if initial_kind
            else "revision-admission-receipt"
        )
        if receipt.get("format") != expected_format:
            unsupported = True
            continue
        if type(receipt.get("version")) is not int:
            raise ValueError("Invalid recognized receipt version.")
        if receipt["version"] != 1:
            unsupported = True
            continue
        if initial_kind:
            initial._members(receipt, ("format", "version", "request", "result"))
            initial._members(receipt["request"], ("action_kind", "raw_evidence_json"))
            result = initial._result_from_payload(receipt["result"])
            if receipt["request"]["action_kind"] != "INITIAL_ADMISSION":
                raise ValueError("Invalid initial admission action.")
            initial._historical_consistency(
                connection, event, result, receipt["request"]["raw_evidence_json"]
            )
            capture_supported = _capture_supported(
                receipt["request"]["raw_evidence_json"]
            )
            if capture_supported:
                result, _, _ = initial._corroborate_initial_receipt(connection, event)
            else:
                unsupported = True
                continue
            anchor = EvidenceAnchor(
                result.claim_id,
                result.revision_id,
                result.evidence_version_after,
                result.status_after,
                result.state_version_after,
            )
            submitted, original_date = (
                result.submitted_at,
                result.original_submission_date,
            )
            counters = RevisionCounters(*result.counters)
            action = "INITIAL_ADMISSION"
            admitted = result.outcome is initial.AdmissionOutcome.ADMITTED
        else:
            initial._members(
                receipt,
                (
                    "format",
                    "version",
                    "request",
                    "result",
                    "occurred_at",
                    "context_before",
                    "context_after",
                    "identity_before",
                    "identity_after",
                    "original_submission",
                    "attempt_event_id",
                    "details",
                ),
            )
            result = replay._result(receipt["result"])
            anchor = result.after.anchor
            if (
                result.event_id != event["event_id"]
                or result.claim_id != target.claim_id
                or anchor.revision_id != target.revision_id
                or anchor.evidence_version != target.evidence_version
            ):
                raise ValueError("Receipt contradicts discovered evidence association.")
            if (result.outcome is RevisionOutcome.ADMITTED) != creator:
                raise ValueError("Admission creator contradicts recorded outcome.")
            replay._identity(receipt["identity_before"])
            replay._identity(receipt["identity_after"])
            receipt_contexts_supported = _receipt_contexts_supported(receipt, result)
            deferred = _DeferredChecks()
            receipt, result, _ = replay._corroborate_revision_receipt(
                connection,
                event,
                verify_history=_context_history,
                check=deferred,
                read_context=_supported_context,
                check_capture=_supported_capture,
                check_projections=_supported_projections,
            )
            unsupported = (
                unsupported or deferred.unsupported or not receipt_contexts_supported
            )
            submitted = replay._stamp(receipt["original_submission"]["submitted_at"])
            original_date = initial._date_text(
                receipt["original_submission"]["business_date"]
            )
            counters = result.after.counters
            action = result.action.value
            admitted = result.outcome is RevisionOutcome.ADMITTED
            if (
                admitted
                and tuple(receipt["identity_after"][name] for name in replay._IDENTITY)
                != current.identity
            ):
                raise ValueError(
                    "Current identity contradicts admitted projection snapshot."
                )
        if (
            submitted != current.original_submitted_at
            or original_date != current.original_submission_date
        ):
            raise ValueError(
                "Receipt original submission contradicts current projections."
            )
        if anchor.state_version > target.state_version:
            raise ValueError("Admission is later than current state.")
        if admitted:
            references.append(
                PrerequisiteAdmissionReference(
                    event["event_id"],
                    action,
                    anchor,
                    submitted,
                    original_date,
                    counters,
                )
            )
    if len(creators) > 1:
        raise ValueError("Multiple creators for current accepted evidence.")
    ids = tuple(event["event_id"] for event in events)
    if unsupported:
        return None, PrerequisiteReason.ADMISSION_FORMAT_UNSUPPORTED, ids
    if not references:
        return None, PrerequisiteReason.ADMISSION_UNPROVEN, ids
    return references[0], None, ids


def _read_prerequisite_snapshot(
    connection: sqlite3.Connection, *, target: EvidenceAnchor
) -> _PrerequisiteSnapshot:
    """Read facts without deciding current eligibility, retries or question kind.

    Deferred caller transactions suffice. Preserve settings, pending writes and
    transaction ownership; observations do not prove committed durability.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Prerequisite reading requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "Standard text decoding and a caller-owned transaction are required."
        )
    if type(target) is not EvidenceAnchor:
        raise TypeError("Target requires an EvidenceAnchor.")
    try:
        acquired = _acquire_current_evidence(connection, claim_id=target.claim_id)
    except MalformedClaimEvidence:
        raise MalformedSemanticPrerequisiteHistory(
            "Malformed current accepted evidence."
        ) from None
    if acquired.anchor != target:
        raise PrerequisiteAnchorConflict(
            "Target differs from current snapshot coordinates."
        )
    try:
        current = _current_evidence(connection, target, acquired)
        context, context_reason, context_ids, supported = _read_contexts(
            connection, current
        )
        admission, admission_reason, admission_ids = _read_admission(
            connection,
            current,
        )
        if admission is not None:
            source = admission.original_after_anchor
            if source == target:
                if admission.counters != current.counters:
                    raise ValueError("Current counters contradict original admission.")
                if admission.action == "INITIAL_ADMISSION" and (
                    current.reason_code is not None
                    or current.question_event_id is not None
                ):
                    raise ValueError("Initial pre-context state contradicts admission.")
                if admission.action == "INITIAL_ADMISSION" and not context_ids:
                    context_reason = None
            elif context is not None:
                if admission.counters != current.counters:
                    raise ValueError(
                        "State-only transitions changed accepted-response counters."
                    )
                # Preserve original receipt coordinates. Context history, rather
                # than rebinding the receipt, corroborates the current state.
                for candidate in supported.values():
                    anchor = candidate.state.anchor
                    if (
                        source.state_version
                        <= anchor.state_version
                        <= target.state_version
                        and (
                            anchor.revision_id != source.revision_id
                            or anchor.evidence_version != source.evidence_version
                        )
                    ):
                        raise ValueError(
                            "State-only context changed admitted evidence."
                        )
        return _PrerequisiteSnapshot(
            current,
            admission,
            context,
            admission_ids,
            context_ids,
            admission_reason,
            None
            if current.supported
            else PrerequisiteReason.CURRENT_EVIDENCE_UNSUPPORTED,
            context_reason,
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise MalformedSemanticPrerequisiteHistory(
            "Malformed or contradictory required prerequisite history."
        ) from None
