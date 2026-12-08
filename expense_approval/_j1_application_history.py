"""Read-only arbitration and application-history corroboration.

The receipt core never invokes context-history or execution-history readers.
No selection is rerun to manufacture authority for a historical receipt.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from expense_approval import j1_application as app
from expense_approval._j1_application_codec import _decode_receipt
from expense_approval._semantic_prerequisite_reader import _context_history
from expense_approval.allowance_policy import assess_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.database import UnsupportedDatabaseSchema, validate_schema
from expense_approval.decision_policy import DecisionContext, recommend_j1
from expense_approval.evaluation_store import _validate_stored_evaluation
from expense_approval.initial_admission import _date_text, _money_text, _one
from expense_approval.revision_admission import RevisionState, _operation_id
from expense_approval.revision_context import (
    _CONTEXT_EVENTS,
    CONTEXT_ESTABLISHED,
    parse_revision_context,
)
from expense_approval.revision_context import (
    _event_context_flat as _event_context,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_execution import read_execution_provenance
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)

APPLICATION_EVENT = "J1_OUTCOME_APPLICATION_RECORDED"
_ACCEPTED = frozenset({app.ApplicationOutcome.APPLIED, app.ApplicationOutcome.HANDOFF})


def _require_snapshot(connection):
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Application history requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "Application history requires standard text and an explicit snapshot."
        )
    if _one(connection, "PRAGMA foreign_keys", ())[0] != 1:
        raise ValueError("Application history requires enforced foreign keys.")
    if validate_schema(connection) != 2:
        raise UnsupportedDatabaseSchema("Application history requires schema v2.")


def _rows(connection, sql, params=()):
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, params).fetchall()


def _stamp(text):
    if type(text) is not str:
        raise app.MalformedJ1ApplicationHistory("Stored instant requires text.")
    # Catch only the actual built-in parser, not dependency calls whose failure
    # might happen to use the same exception class.
    try:
        instant = datetime.fromisoformat(text)
    except ValueError:
        raise app.MalformedJ1ApplicationHistory("Malformed stored instant.") from None
    if instant.utcoffset() is None:
        raise app.MalformedJ1ApplicationHistory("Stored instant must be aware.")
    return app._instant(instant)


def _json_pairs(pairs):
    value = {}
    for name, item in pairs:
        if name in value:
            raise app.MalformedJ1ApplicationHistory("Duplicate persisted JSON member.")
        value[name] = item
    return value


def _json_constant(token):
    raise app.MalformedJ1ApplicationHistory("Nonfinite persisted JSON constant.")


def _json_integer(token):
    try:
        return int(token)
    except ValueError:
        raise app.MalformedJ1ApplicationHistory(
            "Invalid persisted JSON integer."
        ) from None


def _object(text):
    """Application-owned persisted JSON parsing with identifiable failures."""
    if type(text) is not str:
        raise app.MalformedJ1ApplicationHistory("Persisted JSON requires text.")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise app.MalformedJ1ApplicationHistory(
            "Persisted JSON is not UTF-8."
        ) from None
    try:
        value = json.loads(
            text,
            object_pairs_hook=_json_pairs,
            parse_constant=_json_constant,
            parse_int=_json_integer,
        )
    except json.JSONDecodeError:
        raise app.MalformedJ1ApplicationHistory("Malformed persisted JSON.") from None
    if type(value) is not dict:
        raise app.MalformedJ1ApplicationHistory("Persisted JSON requires an object.")
    return value


def _stored_anchor(claim_id, revision_id, evidence_version, status, state_version):
    for value in (claim_id, revision_id):
        if type(value) is not str or not value.strip():
            raise app.MalformedJ1ApplicationHistory("Invalid stored anchor identifier.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise app.MalformedJ1ApplicationHistory(
                "Invalid stored anchor text."
            ) from None
    if any(
        type(value) is not int or value <= 0
        for value in (evidence_version, state_version)
    ):
        raise app.MalformedJ1ApplicationHistory("Invalid stored anchor version.")
    if status is not None and (
        type(status) is not str
        or status
        not in (
            "NEED_INFO",
            "HUMAN_REVIEW",
            "POLICY_RESTRICTION",
            "CANCELLED",
            "PROCESSABLE",
        )
    ):
        raise app.MalformedJ1ApplicationHistory("Invalid stored anchor status.")
    return app.EvidenceAnchor(
        claim_id, revision_id, evidence_version, status, state_version
    )


def _admission_association(connection, row, target, admission):
    """Creation/owner associations only; never inspect a provider response."""
    declared = _stored_anchor(
        admission["claim_id"],
        admission["revision_id"],
        admission["evidence_version"],
        admission["expected_status"],
        admission["expected_state_version"],
    )
    if declared != target or _stamp(admission["admitted_at"]) != _stamp(
        row["started_at"]
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Candidate admission associations contradict evaluation."
        )
    if row["question_kind"] not in ("J1", "J2") or (
        (row["question_kind"] == "J2")
        != (admission["selected_j1_evaluation_id"] is not None)
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Admission has a contradictory question association."
        )
    for field, kind in (
        ("selected_j1_evaluation_id", "J1"),
        ("retry_evaluation_id", row["question_kind"]),
    ):
        identifier = admission[field]
        if identifier is None:
            continue
        witness = _one(
            connection, "SELECT * FROM evaluations WHERE evaluation_id=?", (identifier,)
        )
        if (
            witness is None
            or witness["claim_id"] != target.claim_id
            or witness["question_kind"] != kind
            or witness["completed_at"] is None
            or _stamp(witness["completed_at"]) > _stamp(admission["admitted_at"])
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Admission witness association is contradictory."
            )


def _exclude_non_j1(connection, row, target):
    admission = _one(
        connection,
        "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
        (row["evaluation_id"],),
    )
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (row["claim_id"], row["evidence_version"]),
    )
    if admission is None or revision is None or revision["disposition"] != "ACCEPTED":
        raise app.MalformedJ1ApplicationHistory(
            "Non-J1 discovery lacks its admission source."
        )
    actual = _stored_anchor(
        row["claim_id"],
        revision["revision_id"],
        row["evidence_version"],
        row["expected_status"],
        row["expected_state_version"],
    )
    _admission_association(connection, row, actual, admission)
    if actual != target or row["question_kind"] != "J2":
        raise app.MalformedJ1ApplicationHistory(
            "Candidate admission has a contradictory question owner."
        )


def _candidate(connection, row):
    _validate_stored_evaluation(row)
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (row["claim_id"], row["evidence_version"]),
    )
    if (
        revision is None
        or revision["disposition"] != "ACCEPTED"
        or row["question_kind"] != "J1"
    ):
        raise app.MalformedJ1ApplicationHistory("Candidate has no accepted J1 source.")
    target = _stored_anchor(
        row["claim_id"],
        revision["revision_id"],
        row["evidence_version"],
        row["expected_status"],
        row["expected_state_version"],
    )
    admission = _one(
        connection,
        "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
        (row["evaluation_id"],),
    )
    capture = _one(
        connection,
        "SELECT * FROM semantic_execution_captures WHERE evaluation_id=?",
        (row["evaluation_id"],),
    )
    if admission is not None:
        _admission_association(connection, row, target, admission)
    if capture is not None and (
        admission is None
        or capture["claim_id"] != target.claim_id
        or row["completed_at"] is None
        or _stamp(capture["completed_at"]) != _stamp(row["completed_at"])
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Candidate capture associations contradict evaluation."
        )
    # Known request coordinates are checked even if the profile is unsupported.
    snapshot = _object(row["input_snapshot_json"])
    if (
        snapshot.get("format") == "jev-evaluation-input"
        and snapshot.get("version") == 1
    ):
        # Only dictionary extraction is inside this persisted-shape boundary.
        try:
            raw_anchor = snapshot["anchor"]
            question_kind = snapshot["question_kind"]
            question_revision = snapshot["question_revision"]
            model = snapshot["request"]["model"]
            anchor_fields = (
                "claim_id",
                "revision_id",
                "evidence_version",
                "status",
                "state_version",
            )
            if type(raw_anchor) is not dict or set(raw_anchor) != set(anchor_fields):
                raise app.MalformedJ1ApplicationHistory(
                    "Malformed stored request anchor."
                )
            values = tuple(raw_anchor[name] for name in anchor_fields)
        except (KeyError, TypeError):
            raise app.MalformedJ1ApplicationHistory(
                "Malformed stored request associations."
            ) from None
        if (
            type(snapshot["version"]) is not int
            or _stored_anchor(*values) != target
            or question_kind != "J1"
            or question_revision != row["question_revision"]
            or model != row["model_version"]
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Recognized candidate snapshot associations contradict evaluation."
            )
    return app.J1CandidateObservation(
        row["evaluation_id"],
        target,
        row["evaluation_run_id"],
        row["question_revision"],
        row["model_version"],
        row["input_snapshot_json"],
        _stamp(row["started_at"]),
        _stamp(row["completed_at"]) if row["completed_at"] is not None else None,
        row["write_disposition"],
        admission is not None,
        capture is not None,
    )


def _discover_candidates(connection, *, target):
    """Select exact-anchor attempts, including opaque, pending and legacy rows."""
    _require_snapshot(connection)
    app._exact(target, app.EvidenceAnchor)
    candidates = []
    # Union evaluation/admission coordinates prevents a contradictory owner
    # association from hiding an independently identifiable candidate.
    rows = _rows(
        connection,
        """SELECT DISTINCT e.* FROM evaluations e
            LEFT JOIN semantic_execution_admissions a USING(evaluation_id)
            WHERE (e.claim_id=? AND e.question_kind='J1' AND e.evidence_version=?
                   AND e.expected_status IS ? AND e.expected_state_version=?)
               OR (a.claim_id=? AND a.revision_id=? AND a.evidence_version=?
                   AND a.expected_status IS ? AND a.expected_state_version=?)""",
        (
            target.claim_id,
            target.evidence_version,
            target.status,
            target.state_version,
            target.claim_id,
            target.revision_id,
            target.evidence_version,
            target.status,
            target.state_version,
        ),
    )
    for row in rows:
        if row["question_kind"] != "J1":
            _exclude_non_j1(connection, row, target)
            continue
        candidate = _candidate(connection, row)
        if candidate.target != target:
            raise app.MalformedJ1ApplicationHistory(
                "Candidate source contradicts discovery anchor."
            )
        candidates.append(candidate)
    if not candidates:
        raise LookupError("No J1 evaluation exists at the requested anchor.")
    ordered = app._rank(candidates)
    return app.J1ApplicationSelection(target, ordered, ordered[0].evaluation_id)


def _validate_candidate_observation(connection, saved):
    row = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (saved.evaluation_id,),
    )
    if row is None:
        raise app.MalformedJ1ApplicationHistory("Observed candidate is missing.")
    current = _candidate(connection, row)
    names = (
        "evaluation_id",
        "target",
        "evaluation_run_id",
        "question_revision",
        "model_version",
        "input_snapshot_json",
        "started_at",
        "admission_present",
    )
    if any(getattr(saved, name) != getattr(current, name) for name in names):
        raise app.MalformedJ1ApplicationHistory(
            "Observed candidate creation facts differ."
        )
    if saved.completed_at is not None and (
        saved.completed_at != current.completed_at
        or saved.write_disposition != current.write_disposition
        or saved.capture_present != current.capture_present
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Observed immutable completion facts differ."
        )
    if saved.capture_present and not current.capture_present:
        raise app.MalformedJ1ApplicationHistory("Observed capture is missing.")


def _corroborate_receipt_core(connection, event, record):
    """Nonrecursive row/value linkage only; never call a full history reader.

    Recovery origin enforcement in Slice 2 must add bounded source/ancestor
    corroboration. This core is not independently sufficient origin authority.
    """
    command = record.command
    unsupported = False
    if (
        event["event_kind"],
        event["event_id"],
        event["claim_id"],
        event["evaluation_id"],
        event["revision_id"],
        event["evidence_version"],
        _stamp(event["occurred_at"]),
        event["from_status"],
        event["to_status"],
    ) != (
        APPLICATION_EVENT,
        command.operation_id,
        command.target.claim_id,
        command.evaluation_id,
        command.target.revision_id,
        command.target.evidence_version,
        command.occurred_at,
        record.before.anchor.status,
        record.after.anchor.status,
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Application event contradicts its receipt."
        )
    source = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (command.evaluation_id,),
    )
    if source is None:
        raise app.MalformedJ1ApplicationHistory("Application source is missing.")
    source_observation = _candidate(connection, source)
    if source_observation.target != command.target:
        raise app.MalformedJ1ApplicationHistory(
            "Application source association is contradictory."
        )
    if command.occurred_at < source_observation.started_at:
        raise app.MalformedJ1ApplicationHistory(
            "Application precedes its source start/admission."
        )
    for state in (record.before, record.after):
        revision = _one(
            connection,
            "SELECT * FROM claim_revisions WHERE revision_id=?",
            (state.anchor.revision_id,),
        )
        if revision is None or (
            revision["claim_id"],
            revision["evidence_version"],
            revision["disposition"],
        ) != (state.anchor.claim_id, state.anchor.evidence_version, "ACCEPTED"):
            raise app.MalformedJ1ApplicationHistory(
                "Observed application state has no accepted evidence."
            )
    for observation in (record.context_before, record.context_after):
        if observation.context is None:
            continue
        raw = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (observation.event_id,),
        )
        anchor = observation.context.state.anchor
        if raw is None or (
            raw["claim_id"],
            raw["revision_id"],
            raw["evidence_version"],
            raw["to_status"],
        ) != (
            anchor.claim_id,
            anchor.revision_id,
            anchor.evidence_version,
            anchor.status,
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Required context event associations contradict saved state."
            )
        if observation.event_id == record.issued_context_event_id and (
            raw["event_kind"] != CONTEXT_ESTABLISHED
            or raw["evaluation_id"] != command.evaluation_id
            or _stamp(raw["occurred_at"]) != command.occurred_at
            or raw["from_status"] != record.before.anchor.status
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Emitted context association contradicts application."
            )
        envelope = _object(raw["details_json"]).get("context_after")
        if type(envelope) is not dict:
            raise app.MalformedJ1ApplicationHistory("Context event lacks its envelope.")
        if envelope.get("format") != "revision-admission-context":
            unsupported = True
            continue
        if type(envelope.get("version")) is not int:
            raise app.MalformedJ1ApplicationHistory(
                "Context version requires an integer."
            )
        if envelope["version"] != 1:
            unsupported = True
            continue
        # The public parser supplies its own typed persisted-evidence exception.
        # Dependency failures are not reclassified by this caller.
        parse_revision_context(json.dumps(envelope))
        _, context = _event_context(connection, observation.event_id)
        if context != observation.context:
            raise app.MalformedJ1ApplicationHistory("Receipt/context snapshot differs.")
    if record.selection is not None:
        for candidate in record.selection.candidates:
            _validate_candidate_observation(connection, candidate)
    if record.terminal_decision_event_id is not None:
        # Retirement establishes absence of active after-context authority. A
        # recognized context at that very state contradicts the receipt even
        # when the historical source reader is bounded to the before-state.
        for raw in _rows(
            connection,
            "SELECT * FROM claim_events WHERE claim_id=? AND event_kind IN (?,?,?)",
            (command.target.claim_id, *_CONTEXT_EVENTS),
        ):
            envelope = _object(raw["details_json"]).get("context_after")
            if type(envelope) is not dict:
                continue
            anchor = envelope.get("anchor")
            if (
                type(anchor) is not dict
                or anchor.get("state_version") != record.after.anchor.state_version
            ):
                continue
            if (
                envelope.get("format") != "revision-admission-context"
                or envelope.get("version") != 1
            ):
                unsupported = True
                continue
            _, context = _event_context(connection, raw["event_id"])
            if context.state.anchor.state_version == record.after.anchor.state_version:
                raise app.MalformedJ1ApplicationHistory(
                    "Terminal retirement conflicts with an after-state context."
                )
    if (
        record.assessment is not None
        and record.assessment.financial.assessment is not None
    ):
        financial = record.assessment.financial.assessment
        revision = _one(
            connection,
            "SELECT * FROM claim_revisions WHERE revision_id=?",
            (command.target.revision_id,),
        )
        if financial != assess_allowance(
            ReimbursementCategory(revision["reimbursement_category"]),
            _date_text(revision["invoice_date"]),
            _money_text(revision["requested_reimbursement"]),
            financial.consumed,
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Historical financial observation contradicts accepted projections."
            )
    if unsupported:
        raise app.UnsupportedJ1ApplicationHistory(
            "Required context encoding is unsupported."
        )


def _header_scope(envelope, claim_id, evaluation_id, emitted_context_event_id=None):
    """Read only the fixed v1 command header; never dispatch from stored names."""
    if (
        envelope.get("format") != "j1-application-receipt"
        or type(envelope.get("version")) is not int
        or envelope["version"] != 1
    ):
        return False
    try:
        record_fields = envelope["record"]["fields"]
        if type(record_fields) is not dict:
            return False
        if (
            emitted_context_event_id is not None
            and record_fields.get("issued_context_event_id") == emitted_context_event_id
        ):
            return True
        fields = record_fields["command"]["fields"]
        target = fields["target"]["fields"]
        return (
            fields["evaluation_id"] == evaluation_id or target["claim_id"] == claim_id
        )
    except (KeyError, TypeError):
        return False


@dataclass(frozen=True, slots=True)
class _ApplicationInventory:
    records: tuple[app.J1ApplicationRecord, ...]
    canonical: app.J1ApplicationRecord | None
    unsupported: bool


def _canonical_application(connection, duplicate):
    """Resolve the exact canonical ID, independently of inventory support."""
    event = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (duplicate.canonical_operation_id,),
    )
    if event is None:
        raise app.MalformedJ1ApplicationHistory(
            "Duplicate application has a missing canonical event."
        )
    target = duplicate.command.target
    if (
        event["event_kind"],
        event["claim_id"],
        event["evaluation_id"],
        event["revision_id"],
        event["evidence_version"],
    ) != (
        APPLICATION_EVENT,
        target.claim_id,
        duplicate.command.evaluation_id,
        target.revision_id,
        target.evidence_version,
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Canonical event family or source associations are contradictory."
        )
    if _stamp(event["occurred_at"]) > duplicate.command.occurred_at:
        raise app.MalformedJ1ApplicationHistory(
            "Canonical operation follows its duplicate observation."
        )
    canonical = _decode_receipt(event["details_json"])
    if (
        canonical.outcome not in _ACCEPTED
        or canonical.command.evaluation_id != duplicate.command.evaluation_id
        or canonical.command.target != target
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Canonical application linkage is contradictory."
        )
    _corroborate_receipt_core(connection, event, canonical)
    return canonical


def _discover_application_history(
    connection,
    *,
    claim_id,
    evaluation_id,
    _defer_unsupported=False,
    _emitted_context_event_id=None,
):
    """Complete relevant cross-operation core checks before unsupported return."""
    _require_snapshot(connection)
    app._validate_identifier(claim_id)
    app._validate_identifier(evaluation_id)
    records, unsupported = [], False
    for event in _rows(
        connection,
        "SELECT * FROM claim_events WHERE event_kind=?",
        (APPLICATION_EVENT,),
    ):
        outer_scope = (
            event["claim_id"] == claim_id or event["evaluation_id"] == evaluation_id
        )
        try:
            envelope = _object(event["details_json"])
        except app.MalformedJ1ApplicationHistory:
            if outer_scope:
                raise
            continue
        if not outer_scope and not _header_scope(
            envelope, claim_id, evaluation_id, _emitted_context_event_id
        ):
            continue
        if any(
            event[name] is None
            for name in ("evaluation_id", "revision_id", "evidence_version")
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Application event lacks required outer associations."
            )
        source = _one(
            connection,
            "SELECT * FROM evaluations WHERE evaluation_id=?",
            (event["evaluation_id"],),
        )
        if (
            source is None
            or source["claim_id"] != event["claim_id"]
            or source["evidence_version"] != event["evidence_version"]
            or source["question_kind"] != "J1"
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Application event has contradictory source ownership."
            )
        if _stamp(event["occurred_at"]) < _stamp(source["started_at"]):
            raise app.MalformedJ1ApplicationHistory(
                "Application event precedes its source start/admission."
            )
        try:
            record = _decode_receipt(event["details_json"])
        except app.UnsupportedJ1ApplicationHistory:
            unsupported = True
            continue
        try:
            _corroborate_receipt_core(connection, event, record)
        except app.UnsupportedJ1ApplicationHistory:
            unsupported = True
        records.append(record)
    accepted = [r for r in records if r.outcome in _ACCEPTED]
    by_evaluation, by_transition, emitted = {}, {}, set()
    for record in accepted:
        identifier = record.command.evaluation_id
        if identifier in by_evaluation:
            raise app.MalformedJ1ApplicationHistory(
                "Evaluation has contradictory duplicate accepted applications."
            )
        by_evaluation[identifier] = record
        if record.before != record.after:
            if record.before.anchor in by_transition:
                raise app.MalformedJ1ApplicationHistory(
                    "Two applications consume the same state transition."
                )
            by_transition[record.before.anchor] = record
        if record.issued_context_event_id is not None:
            if record.issued_context_event_id in emitted:
                raise app.MalformedJ1ApplicationHistory(
                    "Context has multiple accepted issuers."
                )
            emitted.add(record.issued_context_event_id)
    for record in records:
        if record.outcome is app.ApplicationOutcome.ALREADY_RECORDED:
            try:
                _canonical_application(connection, record)
            except app.UnsupportedJ1ApplicationHistory:
                unsupported = True
    if unsupported and not _defer_unsupported:
        raise app.UnsupportedJ1ApplicationHistory(
            "Required application history is unsupported."
        )
    return _ApplicationInventory(
        tuple(records), by_evaluation.get(evaluation_id), unsupported
    )


def _corroborate_supported_history(connection, record):
    """Full historical checks; deliberately separate from the receipt core."""
    unsupported = False
    for observation in (record.context_before, record.context_after):
        if observation.context is None:
            continue
        from expense_approval.semantic_requests import UnsupportedClaimEvidence

        try:
            if (
                _context_history(connection, observation.event_id)
                != observation.context
            ):
                raise app.MalformedJ1ApplicationHistory(
                    "Historical context differs from application snapshot."
                )
        except UnsupportedClaimEvidence:
            unsupported = True
    execution = read_execution_provenance(
        connection, evaluation_id=record.command.evaluation_id
    )
    if execution.admission is not None and record.assessment is not None:
        admitted = execution.admission.assessment
        if (
            record.assessment.evidence_admission_event_id is not None
            and record.assessment.evidence_admission_event_id
            != admitted.admission.event_id
        ):
            raise app.MalformedJ1ApplicationHistory(
                "Observed evidence creator contradicts source admission."
            )
        if record.assessment.blocker is app.ApplicationBlocker.THRESHOLDS_CHANGED and (
            record.command.min_confidence,
            record.command.min_probability_margin,
        ) == (admitted.min_confidence, admitted.min_probability_margin):
            raise app.MalformedJ1ApplicationHistory(
                "Threshold-change blocker contradicts immutable thresholds."
            )
    accepted = record.outcome in _ACCEPTED
    if accepted:
        if execution.status is Status.UNSUPPORTED:
            unsupported = True
        elif execution.status is not Status.CAPTURED:
            raise app.MalformedJ1ApplicationHistory(
                "Accepted application has no guarded capture."
            )
        else:
            admission, capture = execution.admission, execution.capture
            a = admission.assessment
            before = (
                a.context.context.state
                if a.context
                else RevisionState(a.target_anchor, None, a.admission.counters, None)
            )
            if (
                a.question_kind != "J1"
                or a.target_anchor != record.command.target
                or before != record.before
                or capture.disposition is not None
                or capture.completed_at > record.command.occurred_at
                or record.assessment.evidence_admission_event_id != a.admission.event_id
            ):
                raise app.MalformedJ1ApplicationHistory(
                    "Accepted application contradicts original source authority."
                )
            if (
                a.context.event_id if a.context else None
            ) != record.context_before.event_id:
                raise app.MalformedJ1ApplicationHistory(
                    "Application before-context contradicts admission."
                )
            financial = record.assessment.financial.assessment
            e = admission.evidence
            if financial != assess_allowance(
                e.category,
                e.invoice_date,
                e.requested_reimbursement,
                financial.consumed,
            ):
                raise app.MalformedJ1ApplicationHistory(
                    "Saved financial observation contradicts source projections."
                )
            try:
                if capture.failure_code is not None:
                    failure = app.J1ApplicationFailure(
                        "RECORDED_FAILURE", capture.failure_code
                    )
                    result = None
                else:
                    result = InterpretedChoice(
                        request=a.request,
                        response_json=capture.response_json,
                        min_confidence=a.min_confidence,
                        min_probability_margin=a.min_probability_margin,
                    )
                    failure = None
            except ResponseInterpretationError as error:
                result, failure = (
                    None,
                    app.J1ApplicationFailure(error.kind, error.reason),
                )
            if record.failure != failure:
                raise app.MalformedJ1ApplicationHistory(
                    "Application failure classification contradicts capture."
                )
            if result is not None:
                if (
                    record.command.min_confidence,
                    record.command.min_probability_margin,
                ) != (a.min_confidence, a.min_probability_margin):
                    raise app.MalformedJ1ApplicationHistory(
                        "Semantic application changed admitted thresholds."
                    )
                counts = record.before.counters
                context = DecisionContext(
                    record.before.anchor,
                    counts.uncertain_item_corrections,
                    counts.reliable_item_corrections,
                    counts.category_corrections,
                    counts.semantic_responses,
                )
                if (
                    recommend_j1(result=result, context=context)
                    != record.recommendation
                ):
                    raise app.MalformedJ1ApplicationHistory(
                        "Application recommendation contradicts supported policy."
                    )
            if (
                record.outcome is app.ApplicationOutcome.HANDOFF
                and record.before != record.after
            ):
                if (
                    a.retry is None
                    or a.retry_evaluation_id != a.retry.evaluation_id
                    or a.context is None
                    or a.context.context.state.reason_code != "TECHNICAL_FAILURE"
                ):
                    raise app.MalformedJ1ApplicationHistory(
                        "Recovery has no named technical-retry source."
                    )
    if unsupported:
        raise app.UnsupportedJ1ApplicationHistory(
            "Required historical application dependencies are unsupported."
        )


def _read_application(connection, *, operation_id):
    _require_snapshot(connection)
    _operation_id(operation_id)
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        raise LookupError("Application operation does not exist.")
    if event["event_kind"] != APPLICATION_EVENT:
        raise app.J1ApplicationConflict("Operation ID belongs to another event family.")
    if any(
        event[name] is None
        for name in ("evaluation_id", "revision_id", "evidence_version")
    ):
        raise app.MalformedJ1ApplicationHistory(
            "Application event lacks required associations."
        )
    inventory = _discover_application_history(
        connection,
        claim_id=event["claim_id"],
        evaluation_id=event["evaluation_id"],
        _defer_unsupported=True,
    )
    record = next(
        (r for r in inventory.records if r.command.operation_id == operation_id), None
    )
    # Independently known cross-record contradictions were checked before any
    # unsupported dependency return. Current claim state is never reassessed.
    unsupported = inventory.unsupported
    for required in inventory.records:
        try:
            _corroborate_supported_history(connection, required)
        except app.UnsupportedJ1ApplicationHistory:
            unsupported = True
    if unsupported:
        raise app.UnsupportedJ1ApplicationHistory(
            "Required application history is unsupported."
        )
    if record is None:
        raise app.MalformedJ1ApplicationHistory(
            "Application is missing from its inventory."
        )
    return record


def _replay_application(connection, command):
    app._exact(command, app.J1ApplicationCommand)
    record = _read_application(connection, operation_id=command.operation_id)
    if record.command != command:
        raise app.J1ApplicationConflict(
            "Operation identifies another application command."
        )
    return app.J1ApplicationResult(record, True, None)
