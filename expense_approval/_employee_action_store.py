"""Inability receipts, flat origin proofs and ordinary-correction supersession."""

import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from uuid import uuid4

from expense_approval import employee_actions as app
from expense_approval._revision_admission_store import (
    _context_payload,
    _json,
    _one,
    _state,
)
from expense_approval.claim_store import get_claim
from expense_approval.initial_admission import _members, _strict_json
from expense_approval.revision_admission import COUNTER_NAMES, RevisionAction
from expense_approval.revision_context import (
    CONTEXT_ESTABLISHED,
    REVISION_ADMITTED,
    ContextMode,
    RevisionContext,
    _context,
    _event_context_flat,
    _revision_fields,
    read_active_revision_context,
)
from expense_approval.semantic_requests import UnsupportedClaimEvidence

EVENT = "CLAIM_EMPLOYEE_INABILITY_RECORDED"
FORMAT = "employee-component-inability-receipt"
RESOLUTION = "resolves_inability_operation_id"
_FIELDS = frozenset({"invoice_item_name", "invoice_item_amount"})


def _require_snapshot(connection):
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Inability requires a SQLite connection.")
    if not connection.in_transaction or connection.text_factory is not str:
        raise ValueError(
            "Inability requires a caller-owned transaction and str decoding."
        )


def _payload(record):
    return dict(
        format=FORMAT,
        version=1,
        command={**asdict(record.command), "kind": record.command.kind.value},
        occurred_at=record.occurred_at.isoformat(timespec="microseconds"),
        outcome=record.outcome.value,
        reason=record.reason,
        before=asdict(record.before),
        after=asdict(record.after),
        context_before_event_id=record.context_before_event_id,
        context_before=_context_payload(record.context_before),
        issued_context_event_id=record.issued_context_event_id,
        context_after=_context_payload(record.context_after),
    )


def _core(connection, event):
    """Validate immutable local associations; never call a full context reader."""
    from expense_approval._revision_admission_replay import _stamp
    from expense_approval._revision_admission_replay import _state as decode_state
    from expense_approval.semantic_requests import EvidenceAnchor

    try:
        node = _strict_json(event["details_json"])
        if type(node) is not dict or type(node.get("version")) is not int:
            raise ValueError(
                "Inability receipt requires an object and integer version."
            )
        if node.get("format") != FORMAT or node["version"] != 1:
            raise app.UnsupportedComponentInabilityHistory(
                "Unsupported inability receipt."
            )
        _members(
            node,
            (
                "format",
                "version",
                "command",
                "occurred_at",
                "outcome",
                "reason",
                "before",
                "after",
                "context_before_event_id",
                "context_before",
                "issued_context_event_id",
                "context_after",
            ),
        )
        c = node["command"]
        _members(c, ("operation_id", "target", "context_event_id", "kind"))
        command = app.ComponentInabilityCommand(
            c["operation_id"],
            EvidenceAnchor(**c["target"]),
            c["context_event_id"],
            app.ComponentInabilityKind(c["kind"]),
        )
        record = app.ComponentInabilityRecord(
            command,
            _stamp(node["occurred_at"]),
            app.ComponentInabilityOutcome(node["outcome"]),
            node["reason"],
            decode_state(node["before"]),
            decode_state(node["after"]),
            node["context_before_event_id"],
            _context(node["context_before"])
            if node["context_before"] is not None
            else None,
            node["issued_context_event_id"],
            _context(node["context_after"])
            if node["context_after"] is not None
            else None,
        )
        if node != _payload(record):
            raise ValueError(
                "Inability receipt differs from its closed representation."
            )
        b = record.before.anchor
        if (
            event["event_kind"] != EVENT
            or event["event_id"] != command.operation_id
            or event["claim_id"] != b.claim_id
            or event["revision_id"] != b.revision_id
            or event["evidence_version"] != b.evidence_version
            or event["evaluation_id"] is not None
            or event["occurred_at"] != node["occurred_at"]
            or event["from_status"] != b.status
            or event["to_status"] != record.after.anchor.status
        ):
            raise ValueError("Inability event differs from its receipt.")
        from expense_approval.revision_context import _accepted_revision

        _accepted_revision(connection, b)
        for identifier, context in (
            (record.context_before_event_id, record.context_before),
            (record.issued_context_event_id, record.context_after),
        ):
            if identifier is not None:
                linked_event, linked = _event_context_flat(connection, identifier)
                if linked != context:
                    raise ValueError(
                        "Inability context differs from its saved snapshot."
                    )
                if identifier == record.issued_context_event_id and (
                    linked_event["event_kind"] != CONTEXT_ESTABLISHED
                    or linked_event["evaluation_id"] is not None
                    or linked_event["occurred_at"] != node["occurred_at"]
                    or linked_event["from_status"] != b.status
                ):
                    raise ValueError(
                        "Inability successor has inconsistent associations."
                    )
        return record
    except app.UnsupportedComponentInabilityHistory:
        raise
    except (ValueError, TypeError, KeyError):
        raise app.MalformedComponentInabilityHistory(
            "Malformed inability history."
        ) from None


def read(connection, operation_id):
    _require_snapshot(connection)
    app._operation_id(operation_id)
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        raise LookupError("Inability operation does not exist.")
    if event["event_kind"] != EVENT:
        raise app.ComponentInabilityConflict(
            "Operation ID identifies another event family."
        )
    record = _core(connection, event)
    if record.context_before_event_id is not None:
        from expense_approval.revision_context import _verify_history

        if (
            _verify_history(connection, record.context_before_event_id)
            != record.context_before
        ):
            raise app.MalformedComponentInabilityHistory(
                "Inability predecessor differs."
            )
    return record


def active_report(connection, event_id, context):
    """Walk only the active preserved-referral chain, using flat history reads."""
    if (
        context.state.reason_code != app.REASON
        or context.mode is not ContextMode.NO_EMPLOYEE_ACTION
    ):
        return None
    seen = set()
    while event_id not in seen:
        seen.add(event_id)
        event, actual = _event_context_flat(connection, event_id)
        if actual != context or context.state.reason_code != app.REASON:
            raise ValueError("Inability predecessor is not its preserved referral.")
        if event["event_kind"] == CONTEXT_ESTABLISHED:
            # Claim-scoped receipt lookup, not timestamp selection or recursive proof.
            with closing(connection.cursor()) as cursor:
                cursor.row_factory = None
                with_rows = cursor.execute(
                    "SELECT event_id FROM claim_events WHERE claim_id=? AND event_kind=? "
                    "AND json_extract(details_json,'$.issued_context_event_id')=?",
                    (context.state.anchor.claim_id, EVENT, event_id),
                ).fetchall()
            if len(with_rows) != 1:
                raise ValueError("Inability context lacks one explicit report origin.")
            receipt_event = _one(
                connection,
                "SELECT * FROM claim_events WHERE event_id=?",
                (with_rows[0][0],),
            )
            record = _core(connection, receipt_event)
            if record.outcome is not app.ComponentInabilityOutcome.REFERRED:
                raise ValueError("Only a successful report can establish inability.")
            return record
        if (
            event["event_kind"] != REVISION_ADMITTED
            or context.previous_context_event_id is None
        ):
            raise ValueError("Invalid preserved inability chain.")
        previous_id = context.previous_context_event_id
        _, previous = _event_context_flat(connection, previous_id)
        if previous.state.anchor.state_version >= context.state.anchor.state_version:
            raise ValueError("Inability predecessor must be earlier.")
        event_id, context = previous_id, previous
    raise ValueError("Cyclic inability history.")


def supersedes(
    connection, record, candidate_fields, resolution=None, *, read_fields=None
):
    if resolution is not None:
        return resolution == record.command.operation_id
    reader = read_fields or _revision_fields
    baseline = reader(connection, record.command.target, _FIELDS)
    n = candidate_fields["invoice_item_name"] != baseline["invoice_item_name"]
    a = candidate_fields["invoice_item_amount"] != baseline["invoice_item_amount"]
    if record.command.kind is app.ComponentInabilityKind.COMPONENT_UNIDENTIFIABLE:
        return n
    if (
        record.command.kind
        is app.ComponentInabilityKind.COMPONENT_AMOUNT_UNIDENTIFIABLE
    ):
        return a
    return n and a


def verify_origin(connection, event_id, context):
    """Adapt unsupported receipts to the existing context-reader boundary."""
    try:
        return active_report(connection, event_id, context)
    except app.UnsupportedComponentInabilityHistory:
        raise UnsupportedClaimEvidence(
            "Unsupported inability origin receipt."
        ) from None


def validate_revision_transition(connection, event, current, previous, read_fields):
    """Corroborate assertion identity and the recorded carry/supersession decision."""
    node = _strict_json(event["details_json"])
    request = node["request"]
    resolution = request.get(RESOLUTION)
    record = active_report(connection, current.previous_context_event_id, previous)
    if resolution is not None and (
        request["action"] != RevisionAction.ORDINARY_CORRECTION.value
        or record is None
        or record.command.operation_id != resolution
    ):
        raise ValueError("Resolution assertion does not identify the active report.")
    if record is None:
        return
    fields = read_fields(connection, current.state.anchor, _FIELDS)
    cleared = supersedes(
        connection, record, fields, resolution, read_fields=read_fields
    )
    if current.mode is not (
        ContextMode.AWAITING_EVALUATION if cleared else ContextMode.NO_EMPLOYEE_ACTION
    ):
        raise ValueError("Revision contradicts kind-specific inability supersession.")
    if not cleared and current.state.reason_code != app.REASON:
        raise ValueError("Preserved inability lost its reason.")


def report(connection, command, occurred_at):
    _require_snapshot(connection)
    if not isinstance(occurred_at, datetime) or occurred_at.utcoffset() is None:
        raise ValueError("Inability time must be timezone aware.")
    timestamp = occurred_at.astimezone(timezone.utc)
    event = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (command.operation_id,),
    )
    if event is not None:
        record = read(connection, command.operation_id)
        if record.command != command:
            raise app.ComponentInabilityConflict(
                "Operation ID identifies a different report."
            )
        return app.ComponentInabilityResult(record, True)
    claim = get_claim(connection, command.target.claim_id)
    if claim is None:
        raise LookupError("Claim does not exist.")
    before = _state(claim)
    context = context_id = None
    outcome = app.ComponentInabilityOutcome
    if before.anchor != command.target:
        selected, reason = outcome.STALE, "CURRENT_ANCHOR_CHANGED"
    elif before.anchor.status not in ("NEED_INFO", "HUMAN_REVIEW"):
        selected, reason = outcome.NOT_EDITABLE, "STATE_NOT_EDITABLE"
    else:
        lookup = read_active_revision_context(
            connection,
            claim_id=command.target.claim_id,
            context_event_id=command.context_event_id,
        )
        context, context_id = lookup.context, lookup.event_id
        if lookup.reason_code is not None:
            selected, reason = outcome.ACTION_NOT_ALLOWED, lookup.reason_code.value
        elif before.reason_code == app.REASON:
            active_report(connection, context_id, context)
            selected, reason = (
                outcome.ALREADY_REFERRED,
                "EMPLOYEE_COMPONENT_INABILITY_ALREADY_RECORDED",
            )
        else:
            selected, reason = outcome.REFERRED, app.REASON
    after = before
    issued = successor = None
    if selected is outcome.REFERRED:
        after = replace(
            before,
            anchor=replace(
                before.anchor,
                status="HUMAN_REVIEW",
                state_version=before.anchor.state_version + 1,
            ),
            reason_code=app.REASON,
            question_event_id=None,
        )
        issued = str(uuid4())
        successor = RevisionContext(
            after,
            ContextMode.NO_EMPLOYEE_ACTION,
            None,
            None,
            context_id,
            context.last_semantic_decision_event_id,
        )
    record = app.ComponentInabilityRecord(
        command,
        timestamp,
        selected,
        reason,
        before,
        after,
        context_id,
        context,
        issued,
        successor,
    )
    connection.execute("SAVEPOINT component_inability")
    try:
        if successor is not None:
            args = (
                after.anchor.state_version,
                before.anchor.claim_id,
                before.anchor.status,
                before.reason_code,
                before.anchor.revision_id,
                before.anchor.evidence_version,
                before.anchor.state_version,
                before.question_event_id,
                *(getattr(before.counters, n) for n in COUNTER_NAMES),
            )
            changed = connection.execute(
                "UPDATE claims SET status='HUMAN_REVIEW',reason_code='EMPLOYEE_COMPONENT_INABILITY',"
                "state_version=?,outstanding_question_event_id=NULL WHERE claim_id=? AND status IS ? "
                "AND reason_code IS ? AND EXISTS(SELECT 1 FROM claim_revisions r "
                "WHERE r.revision_id=? AND r.claim_id=claims.claim_id "
                "AND r.evidence_version=claims.current_evidence_version AND r.disposition='ACCEPTED') "
                "AND current_evidence_version=? "
                "AND state_version=? AND outstanding_question_event_id IS ? AND "
                + " AND ".join(f"{n}=?" for n in COUNTER_NAMES),
                args,
            ).rowcount
            if changed != 1:
                raise RuntimeError("Serialized inability lost its state guard.")
            _event(
                connection,
                record,
                issued,
                CONTEXT_ESTABLISHED,
                {"context_after": _context_payload(successor)},
            )
        _event(connection, record, command.operation_id, EVENT, _payload(record))
        connection.execute("RELEASE SAVEPOINT component_inability")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK TO SAVEPOINT component_inability")
            connection.execute("RELEASE SAVEPOINT component_inability")
        raise
    return app.ComponentInabilityResult(record, False)


def _event(connection, record, identifier, kind, details):
    b = record.before.anchor
    connection.execute(
        "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,"
        "evidence_version,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            b.claim_id,
            record.occurred_at.isoformat(timespec="microseconds"),
            kind,
            b.revision_id,
            b.evidence_version,
            b.status,
            record.after.anchor.status,
            _json(details),
        ),
    )
