"""Final receipt cores and historical proofs; never renew processing authority."""

from expense_approval import _j2_application_history as history
from expense_approval import _revision_admission_replay as replay
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval._revision_admission_store import _state
from expense_approval._semantic_prerequisite_reader import _current_evidence
from expense_approval.allowance_policy import assess_allowance
from expense_approval.claim_store import get_claim
from expense_approval.initial_admission import _one
from expense_approval.revision_admission import _operation_id
from expense_approval.revision_context import (
    _CONTEXT_EVENTS,
    _event_context_flat,
    _verify_history,
)
from expense_approval.semantic_execution import ExecutionEvidence
from expense_approval.semantic_requests import _acquire_current_evidence

EVENT = "FINAL_PROCESSING_RECORDED"


def _recognizable_receipt(envelope):
    node = envelope.get("record")
    return envelope.get("format") == "final-processing-receipt" or (
        type(node) is dict and node.get("record") == "FinalProcessingRecord"
    )


def _evidence(connection, target):
    acquired = _acquire_current_evidence(connection, claim_id=target.claim_id)
    if acquired.anchor != target:
        raise app.MalformedFinalProcessingHistory("Observed evidence anchor differs.")
    current = _current_evidence(connection, target, acquired)
    return ExecutionEvidence(
        current.identity,
        current.invoice_date,
        current.selected_category,
        current.invoice_item_amount,
        current.requested_reimbursement,
        current.original_submitted_at,
        current.original_submission_date,
    )


def _revision(connection, target):
    row = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (target.revision_id,),
    )
    if row is None:
        raise LookupError("Requested revision does not exist.")
    if (row["claim_id"], row["evidence_version"], row["disposition"]) != (
        target.claim_id,
        target.evidence_version,
        "ACCEPTED",
    ):
        raise ValueError("Requested revision is not owned accepted evidence.")
    return row


def _requested_handoff(connection, command):
    event = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (command.handoff_operation_id,),
    )
    if event is None:
        raise LookupError("Handoff operation does not exist.")
    if event["event_kind"] != history.APPLICATION_EVENT:
        envelope = history._object(event["details_json"])
        if envelope.get("format") == "j2-application-receipt":
            raise app.MalformedFinalProcessingHistory(
                "Recognized handoff has a contradictory event kind."
            )
        raise ValueError("Requested handoff belongs to another event family.")
    # This checks raw associations before nested unsupported evidence or caller ownership.
    try:
        handoff = history._read_application(
            connection, operation_id=command.handoff_operation_id
        )
    except j2.UnsupportedJ2ApplicationHistory:
        if event["claim_id"] != command.target.claim_id:
            raise app.UnsupportedFinalProcessingHistory(
                "Handoff ownership cannot be fully corroborated."
            ) from None
        return None
    if handoff.command.target.claim_id != command.target.claim_id:
        raise ValueError("Requested handoff belongs to another claim.")
    if command.occurred_at < handoff.command.occurred_at:
        raise ValueError("Final request precedes its handoff.")
    return handoff


def _header_claims(envelope, claim_id, owned_event_ids):
    if type(envelope) is not dict:
        return False
    fields = (
        envelope.get("record", {}).get("fields", {})
        if type(envelope.get("record")) is dict
        else {}
    )
    if type(fields) is not dict:
        return False
    retired = fields.get("retired_context_event_id")
    if type(retired) is str and retired in owned_event_ids:
        return True
    for name in ("before", "after"):
        node = fields.get(name)
        if type(node) is dict and type(node.get("fields")) is dict:
            anchor = node["fields"].get("anchor")
            if (
                type(anchor) is dict
                and type(anchor.get("fields")) is dict
                and anchor["fields"].get("claim_id") == claim_id
            ):
                return True
    command = fields.get("command")
    if type(command) is dict and type(command.get("fields")) is dict:
        handoff_id = command["fields"].get("handoff_operation_id")
        if type(handoff_id) is str and handoff_id in owned_event_ids:
            return True
        target = command["fields"].get("target")
        if type(target) is dict and type(target.get("fields")) is dict:
            return target["fields"].get("claim_id") == claim_id
    return False


def _outer_evaluation(record):
    h = record.handoff
    if h is not None and (
        h.command.target.revision_id,
        h.command.target.evidence_version,
    ) == (record.before.anchor.revision_id, record.before.anchor.evidence_version):
        return h.command.evaluation_id
    return None


def _terminal_contexts(connection, after):
    """Finish scoped flat associations before terminating on opaque successors."""
    unsupported = False
    for raw in history._rows(
        connection,
        "SELECT * FROM claim_events WHERE event_kind IN (?,?,?)",
        _CONTEXT_EVENTS,
    ):
        outer = raw["claim_id"] == after.claim_id
        try:
            details = history._object(raw["details_json"])
        except j2.MalformedJ2ApplicationHistory:
            if outer:
                raise
            continue
        envelope = details.get("context_after")
        coordinates = envelope.get("anchor") if type(envelope) is dict else None
        if not outer and not (
            type(coordinates) is dict and coordinates.get("claim_id") == after.claim_id
        ):
            continue
        if not outer:
            raise app.MalformedFinalProcessingHistory(
                "Successor context claims a contradictory outer owner."
            )
        if type(coordinates) is dict:
            for key, column in (
                ("claim_id", "claim_id"),
                ("revision_id", "revision_id"),
                ("evidence_version", "evidence_version"),
                ("status", "to_status"),
            ):
                if key in coordinates and coordinates[key] != raw[column]:
                    raise app.MalformedFinalProcessingHistory(
                        "Context inner associations contradict its event."
                    )
            state = coordinates.get("state_version")
            if state is not None and (type(state) is not int or state < 1):
                raise app.MalformedFinalProcessingHistory(
                    "Context state coordinate is malformed."
                )
        else:
            state = None
        # Earlier readable coordinates do not claim terminal successor authority.
        if state is None:
            unsupported = True
            continue
        if state > after.state_version:
            raise app.MalformedFinalProcessingHistory(
                "Recognized context follows immutable terminal state."
            )
        if state != after.state_version:
            continue
        if (
            raw["revision_id"] != after.revision_id
            or raw["evidence_version"] != after.evidence_version
            or raw["to_status"] != after.status
        ):
            raise app.MalformedFinalProcessingHistory(
                "Terminal state has contradictory successor context."
            )
        if (
            type(envelope) is not dict
            or envelope.get("format") != "revision-admission-context"
            or type(envelope.get("version")) is not int
            or envelope["version"] != 1
        ):
            unsupported = True
            continue
        # A supported context at the final after-state is prohibited, not retired
        # by interpreting this same receipt as its own authority.
        raise app.MalformedFinalProcessingHistory(
            "Terminal retirement has an after-state context."
        )
    if unsupported:
        raise app.UnsupportedFinalProcessingHistory(
            "Terminal context evidence is unsupported."
        )


def _record_fields(node):
    return (
        node.get("fields")
        if type(node) is dict and type(node.get("fields")) is dict
        else {}
    )


def _state_coordinates(node):
    return _record_fields(_record_fields(node).get("anchor"))


def _nested_handoff_associations(connection, event, fields):
    """Known nested identity facts precede decoding opaque nested revisions."""
    command = _record_fields(fields.get("command"))
    handoff = _record_fields(fields.get("handoff"))
    source = _record_fields(handoff.get("command"))
    owner = event["claim_id"]
    for coordinates in (
        _record_fields(source.get("target")),
        _state_coordinates(handoff.get("before")),
        _state_coordinates(handoff.get("after")),
    ):
        if "claim_id" in coordinates and coordinates["claim_id"] != owner:
            raise app.MalformedFinalProcessingHistory(
                "Nested handoff claims a contradictory owner."
            )
    identifier = command.get("handoff_operation_id")
    if (
        "operation_id" in source
        and identifier is not None
        and source["operation_id"] != identifier
    ):
        raise app.MalformedFinalProcessingHistory(
            "Nested handoff operation identity differs."
        )
    if type(identifier) is not str:
        return
    raw = _one(connection, "SELECT * FROM claim_events WHERE event_id=?", (identifier,))
    if raw is None:
        return  # Supported decoding/core checks establish required-reference absence.
    if raw["claim_id"] != owner or raw["event_kind"] != history.APPLICATION_EVENT:
        raise app.MalformedFinalProcessingHistory(
            "Nested handoff reference contradicts persisted ownership/kind."
        )
    if "evaluation_id" in source and source["evaluation_id"] != raw["evaluation_id"]:
        raise app.MalformedFinalProcessingHistory(
            "Nested handoff evaluation identity differs."
        )
    persisted = _record_fields(history._object(raw["details_json"]).get("record"))
    stored_node = history._object(raw["details_json"]).get("record")
    embedded_node = fields.get("handoff")
    if (
        type(embedded_node) is dict
        and type(stored_node) is dict
        and embedded_node.get("record")
        == stored_node.get("record")
        == "J2ApplicationRecord"
        and embedded_node != stored_node
    ):
        raise app.MalformedFinalProcessingHistory(
            "Nested handoff snapshot differs from its independent persisted receipt."
        )
    original_command = _record_fields(persisted.get("command"))
    pairs = [
        (
            _record_fields(source.get("target")),
            _record_fields(original_command.get("target")),
        )
    ]
    pairs.extend(
        (_state_coordinates(handoff.get(name)), _state_coordinates(persisted.get(name)))
        for name in ("before", "after")
    )
    for observed, original in pairs:
        for key in (
            "claim_id",
            "revision_id",
            "evidence_version",
            "status",
            "state_version",
        ):
            if key in observed and key in original and observed[key] != original[key]:
                raise app.MalformedFinalProcessingHistory(
                    "Nested handoff coordinates differ from persisted source."
                )


def _observation_associations(connection, event, fields):
    """Only readable ownership/linkage, without decoding required revisions."""
    owner = event["claim_id"]
    before = _state_coordinates(fields.get("before"))
    assessment = _record_fields(fields.get("authority"))
    resolution = _record_fields(assessment.get("current_j1"))
    target = _record_fields(resolution.get("target_anchor"))
    for key in (
        "claim_id",
        "revision_id",
        "evidence_version",
        "status",
        "state_version",
    ):
        if key in target and key in before and target[key] != before[key]:
            raise app.MalformedFinalProcessingHistory(
                "Renewed J1 observation contradicts observed target."
            )
    for identifier in (
        assessment.get("saved_j1_evaluation_id"),
        resolution.get("selected_evaluation_id"),
    ):
        if type(identifier) is str:
            row = _one(
                connection,
                "SELECT claim_id,question_kind FROM evaluations WHERE evaluation_id=?",
                (identifier,),
            )
            if row is not None and (
                row["claim_id"] != owner or row["question_kind"] != "J1"
            ):
                raise app.MalformedFinalProcessingHistory(
                    "Known J1 observation has contradictory ownership/kind."
                )
    for identifier in (
        fields.get("retired_context_event_id"),
        assessment.get("evidence_admission_event_id"),
        _record_fields(fields.get("context_before")).get("event_id"),
        _record_fields(fields.get("context_after")).get("event_id"),
    ):
        if type(identifier) is str:
            row = _one(
                connection,
                "SELECT claim_id FROM claim_events WHERE event_id=?",
                (identifier,),
            )
            if row is not None and row["claim_id"] != owner:
                raise app.MalformedFinalProcessingHistory(
                    "Known context/admission observation has contradictory ownership."
                )


def _core(connection, event, record):
    """Flat associations and terminal effects; no public/context history callbacks."""
    a, b, command = record.before, record.after, record.command
    expected = (
        EVENT,
        command.operation_id,
        command.target.claim_id,
        a.anchor.revision_id,
        a.anchor.evidence_version,
        _outer_evaluation(record),
        a.anchor.status,
        b.anchor.status,
        command.occurred_at,
    )
    actual = (
        event["event_kind"],
        event["event_id"],
        event["claim_id"],
        event["revision_id"],
        event["evidence_version"],
        event["evaluation_id"],
        event["from_status"],
        event["to_status"],
        history._stamp(event["occurred_at"]),
    )
    if actual != expected:
        raise app.MalformedFinalProcessingHistory(
            "Final outer associations contradict receipt."
        )
    for target in (command.target, a.anchor, b.anchor):
        try:
            _revision(connection, target)
        except (LookupError, ValueError):
            raise app.MalformedFinalProcessingHistory(
                "Final receipt has no owning accepted revision."
            ) from None
    raw = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (command.handoff_operation_id,),
    )
    if (
        raw is None
        or raw["event_kind"] != history.APPLICATION_EVENT
        or raw["claim_id"] != command.target.claim_id
    ):
        raise app.MalformedFinalProcessingHistory(
            "Final receipt handoff associations differ."
        )
    if record.handoff is not None:
        decoded = j2.decode_j2_application(raw["details_json"])
        if decoded != record.handoff:
            raise app.MalformedFinalProcessingHistory(
                "Final saved handoff differs from persisted handoff."
            )
        history._corroborate_receipt_core(connection, raw, decoded)
    else:
        # An audit may retain unsupported provenance, never missing ownership.
        history._discover_application_history(
            connection,
            claim_id=raw["claim_id"],
            evaluation_id=raw["evaluation_id"],
            _defer_unsupported=True,
        )
    for observation in (record.context_before, record.context_after):
        if observation.context is not None:
            _, context = _event_context_flat(connection, observation.event_id)
            if context != observation.context:
                raise app.MalformedFinalProcessingHistory(
                    "Final context artifact differs."
                )
    for inventory in (record.source_inventory, record.result_inventory):
        if inventory is not None:
            for candidate in inventory.candidates:
                history._validate_candidate_observation(connection, candidate)
            for identifier in inventory.member_evaluation_ids:
                member = _one(
                    connection,
                    "SELECT * FROM evaluations WHERE evaluation_id=?",
                    (identifier,),
                )
                if member is None:
                    raise app.MalformedFinalProcessingHistory(
                        "Observed result member is missing."
                    )
                history._candidate_membership(connection, member, inventory.target)
    if record.evidence is not None:
        e = record.evidence
        revision = _revision(connection, a.anchor)
        if (
            revision["reimbursement_category"],
            revision["invoice_date"],
            revision["invoice_item_amount"],
            revision["requested_reimbursement"],
        ) != (
            e.category.value,
            e.invoice_date.isoformat(),
            str(e.invoice_item_amount),
            str(e.requested_reimbursement),
        ):
            raise app.MalformedFinalProcessingHistory(
                "Final saved financial evidence differs."
            )
        # Supported raw evidence independently binds the historical identity.
        from expense_approval._semantic_prerequisite_reader import _capture_supported

        if _capture_supported(revision["raw_evidence_json"]):
            replay._projections(
                revision, dict(zip(replay._IDENTITY, e.identity, strict=True))
            )
        claim = get_claim(connection, a.anchor.claim_id)
        if claim is None or (
            history._stamp(claim["submitted_at"]),
            claim["original_submission_date"],
        ) != (e.original_submitted_at, e.original_submission_date.isoformat()):
            raise app.MalformedFinalProcessingHistory(
                "Original submission provenance differs."
            )
        if (
            record.financial.assessment is not None
            and record.financial.assessment
            != assess_allowance(
                e.category,
                e.invoice_date,
                e.requested_reimbursement,
                record.financial.assessment.consumed,
            )
        ):
            raise app.MalformedFinalProcessingHistory(
                "Saved financial arithmetic differs."
            )
    if record.outcome in app.TERMINAL:
        claim = get_claim(connection, a.anchor.claim_id)
        if (
            claim is None
            or _state(claim) != b
            or _evidence(connection, b.anchor) != record.evidence
        ):
            raise app.MalformedFinalProcessingHistory(
                "Terminal projections contradict canonical finality."
            )
        _terminal_contexts(connection, b.anchor)


def _inventory(connection, claim_id):
    records, unsupported = [], False
    terminal_headers = set()
    owned_event_ids = frozenset(
        row["event_id"]
        for row in history._rows(
            connection,
            "SELECT event_id FROM claim_events WHERE claim_id=?",
            (claim_id,),
        )
    )
    for event in history._rows(connection, "SELECT * FROM claim_events"):
        outer = event["claim_id"] == claim_id
        try:
            envelope = history._object(event["details_json"])
        except j2.MalformedJ2ApplicationHistory:
            if outer and event["event_kind"] == EVENT:
                raise app.MalformedFinalProcessingHistory(
                    "Malformed relevant final event."
                ) from None
            continue
        if event["event_kind"] != EVENT and not _recognizable_receipt(envelope):
            continue
        if not outer and not _header_claims(envelope, claim_id, owned_event_ids):
            continue
        if event["event_kind"] != EVENT:
            raise app.MalformedFinalProcessingHistory(
                "Recognizable final receipt has a contradictory event kind."
            )
        # Independently named owner cannot be hidden by an unsupported nested value.
        if not outer:
            raise app.MalformedFinalProcessingHistory(
                "Final event claims contradictory ownership."
            )
        if any(event[name] is None for name in ("revision_id", "evidence_version")):
            raise app.MalformedFinalProcessingHistory(
                "Final event lacks accepted-evidence associations."
            )
        node = envelope.get("record")
        fields = node.get("fields") if type(node) is dict else None
        revision = _one(
            connection,
            "SELECT * FROM claim_revisions WHERE revision_id=?",
            (event["revision_id"],),
        )
        if revision is None or (
            revision["claim_id"],
            revision["evidence_version"],
            revision["disposition"],
        ) != (event["claim_id"], event["evidence_version"], "ACCEPTED"):
            raise app.MalformedFinalProcessingHistory(
                "Final outer evidence has contradictory ownership."
            )
        if event["evaluation_id"] is not None:
            evaluation = _one(
                connection,
                "SELECT * FROM evaluations WHERE evaluation_id=?",
                (event["evaluation_id"],),
            )
            if evaluation is None or (
                evaluation["claim_id"],
                evaluation["evidence_version"],
                evaluation["question_kind"],
            ) != (event["claim_id"], event["evidence_version"], "J2"):
                raise app.MalformedFinalProcessingHistory(
                    "Final outer evaluation has contradictory ownership."
                )
        if type(fields) is dict:
            _nested_handoff_associations(connection, event, fields)
            _observation_associations(connection, event, fields)
            command_node = fields.get("command")
            command_fields = (
                command_node.get("fields") if type(command_node) is dict else None
            )
            if type(command_fields) is dict:
                if (
                    "operation_id" in command_fields
                    and command_fields["operation_id"] != event["event_id"]
                ):
                    raise app.MalformedFinalProcessingHistory(
                        "Known final operation identity contradicts event."
                    )
                target = command_fields.get("target")
                coordinates = target.get("fields") if type(target) is dict else None
                if (
                    type(coordinates) is dict
                    and "claim_id" in coordinates
                    and coordinates["claim_id"] != event["claim_id"]
                ):
                    raise app.MalformedFinalProcessingHistory(
                        "Known final command ownership contradicts event."
                    )
            for name in ("before", "after"):
                state = fields.get(name)
                state_fields = state.get("fields") if type(state) is dict else None
                anchor = (
                    state_fields.get("anchor") if type(state_fields) is dict else None
                )
                coords = anchor.get("fields") if type(anchor) is dict else None
                if type(coords) is dict:
                    status_column = "from_status" if name == "before" else "to_status"
                    if "status" in coords and coords["status"] != event[status_column]:
                        raise app.MalformedFinalProcessingHistory(
                            "Known final state status contradicts outer event."
                        )
                    if "claim_id" in coords and coords["claim_id"] != event["claim_id"]:
                        raise app.MalformedFinalProcessingHistory(
                            "Known final state ownership contradicts event."
                        )
                    if (
                        name == "before"
                        and "revision_id" in coords
                        and "evidence_version" in coords
                        and (
                            coords.get("revision_id"),
                            coords.get("evidence_version"),
                        )
                        != (event["revision_id"], event["evidence_version"])
                    ):
                        raise app.MalformedFinalProcessingHistory(
                            "Known observed evidence contradicts event."
                        )
            outcome = fields.get("outcome")
            if (
                type(outcome) is dict
                and outcome.get("enum") == "FinalOutcome"
                and outcome.get("value") in ("PROCESSABLE", "POLICY_RESTRICTION")
            ):
                # Claimed terminal coordinates identify relevant flat associations
                # even when a required envelope revision cannot be interpreted.
                coordinates = _state_coordinates(fields.get("after"))
                claim = get_claim(connection, event["claim_id"])
                if claim is None:
                    raise app.MalformedFinalProcessingHistory(
                        "Claimed terminal result lacks persisted accepted evidence."
                    )
                projected = {
                    "claim_id": claim["claim_id"],
                    "revision_id": claim["current_revision_id"],
                    "evidence_version": claim["current_evidence_version"],
                    "status": claim["status"],
                    "state_version": claim["state_version"],
                }
                for name, expected in projected.items():
                    if name in coordinates and (
                        type(coordinates[name]) is not type(expected)
                        or coordinates[name] != expected
                    ):
                        raise app.MalformedFinalProcessingHistory(
                            "Readable terminal coordinates contradict persisted projections."
                        )
                if set(coordinates) == {
                    "claim_id",
                    "revision_id",
                    "evidence_version",
                    "status",
                    "state_version",
                }:
                    from expense_approval.semantic_requests import EvidenceAnchor

                    try:
                        after = EvidenceAnchor(**coordinates)
                    except (TypeError, ValueError):
                        raise app.MalformedFinalProcessingHistory(
                            "Claimed terminal coordinates are malformed."
                        ) from None
                    try:
                        _terminal_contexts(connection, after)
                    except app.UnsupportedFinalProcessingHistory:
                        unsupported = True
                if (
                    envelope.get("format") == "final-processing-receipt"
                    and type(envelope.get("version")) is int
                    and envelope["version"] == 1
                ):
                    terminal_headers.add(event["event_id"])
                    if len(terminal_headers) > 1:
                        raise app.MalformedFinalProcessingHistory(
                            "Duplicate accepted final headers."
                        )
        try:
            record = app.decode_final_processing(event["details_json"])
            if record.command.target.claim_id != event["claim_id"]:
                raise app.MalformedFinalProcessingHistory(
                    "Final inner/outer owners differ."
                )
            _core(connection, event, record)
            records.append(record)
        except (
            app.UnsupportedFinalProcessingHistory,
            j2.UnsupportedJ2ApplicationHistory,
        ):
            unsupported = True
    canonical = [r for r in records if r.outcome in app.TERMINAL]
    if len(canonical) > 1:
        raise app.MalformedFinalProcessingHistory(
            "Claim has duplicate canonical final receipts."
        )
    return tuple(records), canonical[0] if canonical else None, unsupported


def _full(connection, record):
    # Unsupported observations on audit-only records are not fabricated proofs.
    if record.handoff is not None:
        saved = history._read_application(
            connection, operation_id=record.command.handoff_operation_id
        )
        if saved != record.handoff:
            raise app.MalformedFinalProcessingHistory("Historical handoff differs.")
    if record.context_before.context is not None:
        if (
            _verify_history(connection, record.context_before.event_id)
            != record.context_before.context
        ):
            raise app.MalformedFinalProcessingHistory(
                "Historical predecessor context differs."
            )
    if record.authority is not None and record.authority.current_j1 is not None:
        history._corroborate_j1_observation(connection, record.authority.current_j1)
    if record.outcome in app.TERMINAL:
        from expense_approval.semantic_execution import read_execution_provenance

        original = read_execution_provenance(
            connection, evaluation_id=record.handoff.command.evaluation_id
        )
        if original.admission is None:
            raise app.UnsupportedFinalProcessingHistory(
                "Original final-processing source is unsupported."
            )
        if original.admission.evidence != record.evidence:
            raise app.MalformedFinalProcessingHistory(
                "Final evidence differs from original admitted source."
            )


def _read(connection, *, operation_id):
    history._require_snapshot(connection)
    _operation_id(operation_id)
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        raise LookupError("Final operation does not exist.")
    if event["event_kind"] != EVENT:
        try:
            envelope = history._object(event["details_json"])
        except j2.MalformedJ2ApplicationHistory:
            envelope = {}
        if _recognizable_receipt(envelope):
            raise app.MalformedFinalProcessingHistory(
                "Recognizable final receipt has a contradictory event kind."
            )
        raise app.FinalProcessingConflict("Operation belongs to another event family.")
    records, _, unsupported = _inventory(connection, event["claim_id"])
    for record in records:
        try:
            _full(connection, record)
        except (
            j2.UnsupportedJ2ApplicationHistory,
            app.UnsupportedFinalProcessingHistory,
        ):
            unsupported = True
    if unsupported:
        raise app.UnsupportedFinalProcessingHistory(
            "Required final history is unsupported."
        )
    record = next((r for r in records if r.command.operation_id == operation_id), None)
    if record is None:
        raise app.MalformedFinalProcessingHistory(
            "Final receipt is absent from its inventory."
        )
    return record


def _terminal_retirement(connection, claim_id):
    """Current-terminal adapter: flat core only, never full final history."""
    claim = get_claim(connection, claim_id)
    if claim is None or claim["status"] not in ("PROCESSABLE", "POLICY_RESTRICTION"):
        return False
    records, canonical, unsupported = _inventory(connection, claim_id)
    marker = claim["reason_code"] in (
        "FINAL_CHECKS_PASSED",
        "FINAL_ALLOWANCE_EXCEEDED",
        "FINAL_DUPLICATE_CONFLICT",
    )
    if unsupported or (marker and canonical is None):
        raise app.UnsupportedFinalProcessingHistory(
            "M17 terminal retirement cannot be proven."
        )
    return canonical is not None
