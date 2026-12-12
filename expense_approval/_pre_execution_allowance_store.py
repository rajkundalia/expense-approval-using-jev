"""C1 receipt persistence and bounded terminal retirement; no semantic routing."""

import sqlite3
from dataclasses import replace
from datetime import datetime
from decimal import InvalidOperation

from expense_approval import pre_execution_allowance as app
from expense_approval._j1_application_codec import _decode, _encode
from expense_approval._revision_admission_store import _state
from expense_approval._semantic_execution_codec import _json, _members, _object
from expense_approval._semantic_prerequisite_reader import _rows
from expense_approval.claim_store import get_claim
from expense_approval.database import validate_schema, write_transaction
from expense_approval.initial_admission import _one
from expense_approval.revision_admission import COUNTER_NAMES
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    PrerequisiteReason,
    assess_semantic_prerequisites,
)

EVENT = "PRE_EXECUTION_ALLOWANCE_RECORDED"
FORMAT = "pre-execution-allowance-receipt"
COMMAND_FIELDS = (
    "operation_id",
    "target",
    "question_kind",
    "retry_evaluation_id",
    "min_confidence",
    "min_probability_margin",
    "occurred_at",
)
RECORD_FIELDS = (
    "reason",
    "before",
    "after",
    "assessment",
    "retired_context_event_id",
)


def _encode_receipt(record):
    return _json(
        dict(
            format=FORMAT,
            version=1,
            command={
                name: _encode(getattr(record.command, name)) for name in COMMAND_FIELDS
            },
            outcome=record.outcome.value,
            **{name: _encode(getattr(record, name)) for name in RECORD_FIELDS},
        )
    )


def _decode_receipt(text):
    try:
        node = _object(text)
        if type(node.get("version")) is not int:
            raise ValueError("Receipt version must be an integer.")
        if node.get("format") != FORMAT or node["version"] != 1:
            raise app.UnsupportedPreExecutionRestrictionHistory(
                "Unsupported C1 receipt."
            )
        _members(node, ("format", "version", "command", "outcome", *RECORD_FIELDS))
        _members(node["command"], COMMAND_FIELDS)
        command = app.PreExecutionRestrictionCommand(
            **{name: _decode(node["command"][name]) for name in COMMAND_FIELDS}
        )
        record = app.PreExecutionRestrictionRecord(
            command,
            app.RestrictionOutcome(node["outcome"]),
            **{name: _decode(node[name]) for name in RECORD_FIELDS},
        )
        if _json(node) != _encode_receipt(record):
            raise ValueError("Receipt is outside its closed grammar.")
        return record
    except app.UnsupportedPreExecutionRestrictionHistory:
        raise
    except (ValueError, TypeError, KeyError, InvalidOperation):
        raise app.MalformedPreExecutionRestrictionHistory(
            "Malformed C1 receipt."
        ) from None


def _core(connection, event):
    """Flat associations only: safe from current-context reader callbacks."""
    record = _decode_receipt(event["details_json"])
    c, a, b = record.command, record.before, record.after
    if (
        event["event_kind"] != EVENT
        or event["event_id"] != c.operation_id
        or event["claim_id"] != a.anchor.claim_id
        or event["revision_id"] != a.anchor.revision_id
        or event["evidence_version"] != a.anchor.evidence_version
        or event["evaluation_id"] is not None
        or event["occurred_at"] != c.occurred_at.isoformat()
        or event["from_status"] != a.anchor.status
        or event["to_status"] != b.anchor.status
    ):
        raise app.MalformedPreExecutionRestrictionHistory(
            "C1 event associations disagree."
        )
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (a.anchor.revision_id,),
    )
    if revision is None or (
        revision["claim_id"],
        revision["evidence_version"],
        revision["disposition"],
    ) != (a.anchor.claim_id, a.anchor.evidence_version, "ACCEPTED"):
        raise app.MalformedPreExecutionRestrictionHistory(
            "C1 observed evidence is not accepted."
        )
    assessment = record.assessment
    if assessment is not None and assessment.admission is not None:
        ref = assessment.admission
        source = ref.original_after_anchor
        admission = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (ref.event_id,)
        )
        if admission is None or (
            admission["claim_id"],
            admission["revision_id"],
            admission["evidence_version"],
        ) != (source.claim_id, source.revision_id, source.evidence_version):
            raise app.MalformedPreExecutionRestrictionHistory(
                "C1 admission association differs."
            )
        if c.occurred_at < datetime.fromisoformat(admission["occurred_at"]):
            raise app.MalformedPreExecutionRestrictionHistory("C1 precedes admission.")
    if record.outcome is app.RestrictionOutcome.RESTRICTED:
        claim = get_claim(connection, a.anchor.claim_id)
        if claim is None or _state(claim) != b:
            raise app.MalformedPreExecutionRestrictionHistory(
                "C1 terminal projections differ."
            )
        from expense_approval._final_processing_history import _terminal_contexts
        from expense_approval.final_processing import (
            MalformedFinalProcessingHistory,
            UnsupportedFinalProcessingHistory,
        )

        try:
            _terminal_contexts(connection, b.anchor)
        except UnsupportedFinalProcessingHistory:
            raise app.UnsupportedPreExecutionRestrictionHistory(
                "C1 terminal context evidence is unsupported."
            ) from None
        except MalformedFinalProcessingHistory:
            raise app.MalformedPreExecutionRestrictionHistory(
                "C1 terminal context evidence contradicts retirement."
            ) from None
    return record


def read(connection, operation_id):
    if not connection.in_transaction or connection.text_factory is not str:
        raise ValueError(
            "C1 history requires a caller-owned snapshot and str decoding."
        )
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        raise LookupError("C1 operation does not exist.")
    if event["event_kind"] != EVENT:
        raise app.PreExecutionRestrictionConflict(
            "Operation belongs to another event family."
        )
    record = _core(connection, event)
    a = record.assessment
    if a is not None and a.context is not None:
        from expense_approval.revision_context import _verify_history

        if _verify_history(connection, a.context.event_id) != a.context.context:
            raise app.MalformedPreExecutionRestrictionHistory(
                "C1 historical context differs."
            )
    if a is not None and a.admission is not None:
        event = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (a.admission.event_id,),
        )
        if a.admission.action == "INITIAL_ADMISSION":
            from expense_approval.initial_admission import _corroborate_initial_receipt

            _corroborate_initial_receipt(connection, event)
        else:
            from expense_approval._revision_admission_replay import (
                _corroborate_revision_receipt,
            )

            _corroborate_revision_receipt(connection, event)
    return record


def terminal_retirement(connection, claim_id):
    """Recognize C1 retirement without recursively reading admission history."""
    claim = get_claim(connection, claim_id)
    if claim is None or claim["status"] != "POLICY_RESTRICTION":
        return False
    events = _rows(
        connection,
        "SELECT * FROM claim_events WHERE claim_id=? AND event_kind=?",
        (claim_id, EVENT),
    )
    restricted = []
    for event in events:
        record = _core(connection, event)
        if record.outcome is app.RestrictionOutcome.RESTRICTED:
            restricted.append(record)
    if len(restricted) > 1:
        raise app.MalformedPreExecutionRestrictionHistory(
            "Multiple C1 terminal transitions."
        )
    if claim["reason_code"] == app.REASON and not restricted:
        raise app.UnsupportedPreExecutionRestrictionHistory(
            "C1 retirement receipt is missing."
        )
    return bool(restricted)


def _persist(connection, record):
    c, a, b = record.command, record.before, record.after
    if record.outcome is app.RestrictionOutcome.RESTRICTED:
        count = connection.execute(
            "UPDATE claims SET status=?,reason_code=?,state_version=?,outstanding_question_event_id=NULL "
            "WHERE claim_id=? AND status IS ? AND reason_code IS ? AND current_evidence_version=? "
            "AND state_version=? AND outstanding_question_event_id IS ? AND "
            + " AND ".join(f"{name}=?" for name in COUNTER_NAMES),
            (
                b.anchor.status,
                b.reason_code,
                b.anchor.state_version,
                a.anchor.claim_id,
                a.anchor.status,
                a.reason_code,
                a.anchor.evidence_version,
                a.anchor.state_version,
                a.question_event_id,
                *(getattr(a.counters, name) for name in COUNTER_NAMES),
            ),
        ).rowcount
        if count != 1:
            raise RuntimeError("Serialized C1 write lost its state guard.")
    connection.execute(
        "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,evidence_version,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            c.operation_id,
            a.anchor.claim_id,
            c.occurred_at.isoformat(),
            EVENT,
            a.anchor.revision_id,
            a.anchor.evidence_version,
            a.anchor.status,
            b.anchor.status,
            _encode_receipt(record),
        ),
    )
    return app.PreExecutionRestrictionResult(record, False)


def _run(connection, command, settings):
    event = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (command.operation_id,),
    )
    if event is not None:
        record = read(connection, command.operation_id)
        if record.command != command:
            raise app.PreExecutionRestrictionConflict(
                "Operation identifies another C1 command."
            )
        return app.PreExecutionRestrictionResult(record, True)
    claim = get_claim(connection, command.target.claim_id)
    if claim is None:
        raise LookupError("Claim has no current accepted evidence.")
    before = _state(claim)
    if before.anchor != command.target:
        record = app.PreExecutionRestrictionRecord(
            command,
            app.RestrictionOutcome.STALE,
            "CURRENT_ANCHOR_CHANGED",
            before,
            before,
        )
    else:
        assessment = assess_semantic_prerequisites(
            connection,
            target=command.target,
            question_kind=command.question_kind,
            settings=settings,
            retry_evaluation_id=command.retry_evaluation_id,
        )
        times = []
        if assessment.admission:
            admission_event = _one(
                connection,
                "SELECT occurred_at FROM claim_events WHERE event_id=?",
                (assessment.admission.event_id,),
            )
            times.append(datetime.fromisoformat(admission_event[0]))
        if assessment.context:
            context_event = _one(
                connection,
                "SELECT occurred_at FROM claim_events WHERE event_id=?",
                (assessment.context.event_id,),
            )
            times.append(datetime.fromisoformat(context_event[0]))
        if assessment.retry and assessment.retry.completed_at:
            times.append(assessment.retry.completed_at)
        if any(command.occurred_at < instant for instant in times):
            raise ValueError("C1 operation precedes its required authority.")
        deficient = assessment.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED
        outcome = (
            app.RestrictionOutcome.RESTRICTED
            if deficient
            else app.RestrictionOutcome.NOT_REQUIRED
            if assessment.outcome is PrerequisiteOutcome.ELIGIBLE
            else app.RestrictionOutcome.BLOCKED
        )
        after = (
            replace(
                before,
                anchor=replace(
                    before.anchor,
                    status="POLICY_RESTRICTION",
                    state_version=before.anchor.state_version + 1,
                ),
                reason_code=app.REASON,
                question_event_id=None,
            )
            if deficient
            else before
        )
        record = app.PreExecutionRestrictionRecord(
            command,
            outcome,
            app.REASON if deficient else assessment.reason_code.value,
            before,
            after,
            assessment,
            assessment.context.event_id if deficient and assessment.context else None,
        )
    return _persist(connection, record)


def restrict(connection, command, settings):
    if connection.in_transaction:
        raise ValueError("C1 owns its transaction; nesting is prohibited.")
    if (
        connection.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
        or connection.isolation_level is not None
    ):
        raise ValueError("Use the explicit-transaction connection convention.")
    with write_transaction(connection):
        if (
            connection.text_factory is not str
            or _one(connection, "PRAGMA foreign_keys", ())[0] != 1
            or validate_schema(connection) != 2
        ):
            raise ValueError("C1 requires schema v2, foreign keys and str decoding.")
        result = _run(connection, command, settings)
    return result
