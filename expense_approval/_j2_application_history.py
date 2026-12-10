"""Read-only arbitration and application-history corroboration.

The receipt core never invokes context-history or execution-history readers.
No selection is rerun to manufacture authority for a historical receipt.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from expense_approval import j2_application as app
from expense_approval._j2_application_codec import _decode_receipt
from expense_approval._semantic_prerequisite_reader import _context_history
from expense_approval.allowance_policy import assess_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.database import UnsupportedDatabaseSchema, validate_schema
from expense_approval.decision_policy import DecisionContext, recommend_j2
from expense_approval.evaluation_store import _validate_stored_evaluation
from expense_approval.initial_admission import _date_text, _money_text, _one
from expense_approval.revision_admission import RevisionState, _operation_id
from expense_approval.revision_context import (
    _CONTEXT_EVENTS,
    CONTEXT_ESTABLISHED,
    ContextMode,
    parse_revision_context,
)
from expense_approval.revision_context import (
    _event_context_flat as _event_context,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_execution import read_execution_provenance
from expense_approval.semantic_requests import UnsupportedClaimEvidence
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)

APPLICATION_EVENT = "J2_OUTCOME_APPLICATION_RECORDED"
_ACCEPTED = frozenset({app.ApplicationOutcome.APPLIED, app.ApplicationOutcome.HANDOFF})


def _require_snapshot(
    connection: sqlite3.Connection, *, validate_database: bool = True
) -> None:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("Application history requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "Application history requires standard text and an explicit snapshot."
        )
    if _one(connection, "PRAGMA foreign_keys", ())[0] != 1:
        raise ValueError("Application history requires enforced foreign keys.")
    if validate_database and validate_schema(connection) != 2:
        raise UnsupportedDatabaseSchema("Application history requires schema v2.")


def _rows(
    connection: sqlite3.Connection, sql: str, params: tuple = ()
) -> list[sqlite3.Row]:
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, params).fetchall()


def _stamp(text: str) -> datetime:
    if type(text) is not str:
        raise app.MalformedJ2ApplicationHistory("Stored instant requires text.")
    # Catch only the actual built-in parser, not dependency calls whose failure
    # might happen to use the same exception class.
    try:
        instant = datetime.fromisoformat(text)
    except ValueError:
        raise app.MalformedJ2ApplicationHistory("Malformed stored instant.") from None
    if instant.utcoffset() is None:
        raise app.MalformedJ2ApplicationHistory("Stored instant must be aware.")
    return app._instant(instant)


def _json_pairs(pairs):
    value = {}
    for name, item in pairs:
        if name in value:
            raise app.MalformedJ2ApplicationHistory("Duplicate persisted JSON member.")
        value[name] = item
    return value


def _json_constant(token):
    raise app.MalformedJ2ApplicationHistory("Nonfinite persisted JSON constant.")


def _json_integer(token):
    try:
        return int(token)
    except ValueError:
        raise app.MalformedJ2ApplicationHistory(
            "Invalid persisted JSON integer."
        ) from None


def _object(text: str) -> dict:
    """Application-owned persisted JSON parsing with identifiable failures."""
    if type(text) is not str:
        raise app.MalformedJ2ApplicationHistory("Persisted JSON requires text.")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise app.MalformedJ2ApplicationHistory(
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
        raise app.MalformedJ2ApplicationHistory("Malformed persisted JSON.") from None
    if type(value) is not dict:
        raise app.MalformedJ2ApplicationHistory("Persisted JSON requires an object.")
    return value


def _stored_anchor(claim_id, revision_id, evidence_version, status, state_version):
    for value in (claim_id, revision_id):
        if type(value) is not str or not value.strip():
            raise app.MalformedJ2ApplicationHistory("Invalid stored anchor identifier.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise app.MalformedJ2ApplicationHistory(
                "Invalid stored anchor text."
            ) from None
    if any(
        type(value) is not int or value <= 0
        for value in (evidence_version, state_version)
    ):
        raise app.MalformedJ2ApplicationHistory("Invalid stored anchor version.")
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
        raise app.MalformedJ2ApplicationHistory("Invalid stored anchor status.")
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
        raise app.MalformedJ2ApplicationHistory(
            "Candidate admission associations contradict evaluation."
        )
    if row["question_kind"] not in ("J1", "J2") or (
        (row["question_kind"] == "J2")
        != (admission["selected_j1_evaluation_id"] is not None)
    ):
        raise app.MalformedJ2ApplicationHistory(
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
            raise app.MalformedJ2ApplicationHistory(
                "Admission witness association is contradictory."
            )


def _exclude_non_j2(connection, row, target):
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
        raise app.MalformedJ2ApplicationHistory(
            "Non-J2 discovery lacks its admission source."
        )
    actual = _stored_anchor(
        row["claim_id"],
        revision["revision_id"],
        row["evidence_version"],
        row["expected_status"],
        row["expected_state_version"],
    )
    _admission_association(connection, row, actual, admission)
    if actual != target or row["question_kind"] != "J1":
        raise app.MalformedJ2ApplicationHistory(
            "Candidate admission has a contradictory question owner."
        )


def _candidate(
    connection: sqlite3.Connection, row: sqlite3.Row
) -> app.J2CandidateObservation:
    _validate_stored_evaluation(row)
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (row["claim_id"], row["evidence_version"]),
    )
    if (
        revision is None
        or revision["disposition"] != "ACCEPTED"
        or row["question_kind"] != "J2"
    ):
        raise app.MalformedJ2ApplicationHistory("Candidate has no accepted J2 source.")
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
        raise app.MalformedJ2ApplicationHistory(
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
                raise app.MalformedJ2ApplicationHistory(
                    "Malformed stored request anchor."
                )
            values = tuple(raw_anchor[name] for name in anchor_fields)
        except (KeyError, TypeError):
            raise app.MalformedJ2ApplicationHistory(
                "Malformed stored request associations."
            ) from None
        if (
            type(snapshot["version"]) is not int
            or _stored_anchor(*values) != target
            or question_kind != "J2"
            or question_revision != row["question_revision"]
            or model != row["model_version"]
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Recognized candidate snapshot associations contradict evaluation."
            )
    return app.J2CandidateObservation(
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


def _candidate_rows(connection, target):
    """Union raw evaluation/admission associations, without interpreting outcomes."""
    return _rows(
        connection,
        """SELECT DISTINCT e.* FROM evaluations e
            LEFT JOIN semantic_execution_admissions a USING(evaluation_id)
            WHERE (e.claim_id=? AND e.question_kind='J2' AND e.evidence_version=?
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


def _candidate_membership(connection, row, target):
    """Flat membership proof independent of interpretation and candidate ordering."""
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (row["claim_id"], row["evidence_version"]),
    )
    if revision is None or revision["disposition"] != "ACCEPTED":
        raise app.MalformedJ2ApplicationHistory("Candidate has no accepted source.")
    actual = _stored_anchor(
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
    if admission is not None:
        _admission_association(connection, row, actual, admission)
    if actual != target or row["question_kind"] != "J2":
        raise app.MalformedJ2ApplicationHistory(
            "Candidate source contradicts discovery anchor."
        )


def _candidate_population(connection, *, target):
    """Empty-capable scan; finish relevant integrity inspection after unsupported rows.

    Members establish presence independently of a complete/rankable inventory.
    No selection or favorable interpretation is needed at a recovery result anchor.
    """
    _require_snapshot(connection)
    app._exact(target, app.EvidenceAnchor)
    candidates, members, unsupported = [], [], False
    for row in _candidate_rows(connection, target):
        if row["question_kind"] != "J2":
            _exclude_non_j2(connection, row, target)
            continue
        try:
            _candidate_membership(connection, row, target)
        except (app.UnsupportedJ2ApplicationHistory, UnsupportedClaimEvidence):
            unsupported = True
            continue
        members.append(row["evaluation_id"])
        try:
            candidate = _candidate(connection, row)
        except (app.UnsupportedJ2ApplicationHistory, UnsupportedClaimEvidence):
            unsupported = True
            continue
        if candidate.target != target:
            raise app.MalformedJ2ApplicationHistory(
                "Candidate source contradicts discovery anchor."
            )
        candidates.append(candidate)
    return tuple(candidates), tuple(sorted(members)), unsupported


def _discover_candidates(
    connection: sqlite3.Connection, *, target: app.EvidenceAnchor
) -> app.J2ApplicationSelection:
    """Select exact-anchor attempts, including opaque, pending and legacy rows."""
    _require_snapshot(connection)
    app._exact(target, app.EvidenceAnchor)
    candidates, _, unsupported = _candidate_population(connection, target=target)
    if unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required candidate arbitration is unsupported."
        )
    if not candidates:
        raise LookupError("No J2 evaluation exists at the requested anchor.")
    ordered = app._rank(candidates)
    return app.J2ApplicationSelection(target, ordered, ordered[0].evaluation_id)


def _validate_candidate_observation(connection, saved):
    row = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (saved.evaluation_id,),
    )
    if row is None:
        raise app.MalformedJ2ApplicationHistory("Observed candidate is missing.")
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
        raise app.MalformedJ2ApplicationHistory(
            "Observed candidate creation facts differ."
        )
    if saved.completed_at is not None and (
        saved.completed_at != current.completed_at
        or saved.write_disposition != current.write_disposition
        or saved.capture_present != current.capture_present
    ):
        raise app.MalformedJ2ApplicationHistory(
            "Observed immutable completion facts differ."
        )
    if saved.capture_present and not current.capture_present:
        raise app.MalformedJ2ApplicationHistory("Observed capture is missing.")


def _corroborate_receipt_core(
    connection: sqlite3.Connection, event: sqlite3.Row, record: app.J2ApplicationRecord
) -> None:
    """Nonrecursive row/value linkage only; never call a full history reader.

    Bounded source/ancestor corroboration is separate. This core is not
    independently sufficient origin authority.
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
        raise app.MalformedJ2ApplicationHistory(
            "Application event contradicts its receipt."
        )
    source = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (command.evaluation_id,),
    )
    if source is None:
        raise app.MalformedJ2ApplicationHistory("Application source is missing.")
    source_observation = _candidate(connection, source)
    if source_observation.target != command.target:
        raise app.MalformedJ2ApplicationHistory(
            "Application source association is contradictory."
        )
    if command.occurred_at < source_observation.started_at:
        raise app.MalformedJ2ApplicationHistory(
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
            raise app.MalformedJ2ApplicationHistory(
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
            raise app.MalformedJ2ApplicationHistory(
                "Required context event associations contradict saved state."
            )
        if observation.event_id == record.issued_context_event_id and (
            raw["event_kind"] != CONTEXT_ESTABLISHED
            or raw["evaluation_id"] != command.evaluation_id
            or _stamp(raw["occurred_at"]) != command.occurred_at
            or raw["from_status"] != record.before.anchor.status
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Emitted context association contradicts application."
            )
        envelope = _object(raw["details_json"]).get("context_after")
        if type(envelope) is not dict:
            raise app.MalformedJ2ApplicationHistory("Context event lacks its envelope.")
        if envelope.get("format") != "revision-admission-context":
            unsupported = True
            continue
        if type(envelope.get("version")) is not int:
            raise app.MalformedJ2ApplicationHistory(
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
            raise app.MalformedJ2ApplicationHistory("Receipt/context snapshot differs.")
    _corroborate_question(connection, record)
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
                raise app.MalformedJ2ApplicationHistory(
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
            raise app.MalformedJ2ApplicationHistory(
                "Historical financial observation contradicts accepted projections."
            )
    if unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required context encoding is unsupported."
        )


def _corroborate_question(
    connection: sqlite3.Connection, record: app.J2ApplicationRecord
) -> None:
    question = record.issued_question
    if question is None:
        return
    row = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (question.event_id,)
    )
    if row is None or (
        row["event_kind"],
        row["claim_id"],
        row["revision_id"],
        row["evidence_version"],
        row["evaluation_id"],
        _stamp(row["occurred_at"]),
    ) != (
        "CLAIM_SEMANTIC_QUESTION_RECORDED",
        question.anchor.claim_id,
        question.anchor.revision_id,
        question.anchor.evidence_version,
        record.command.evaluation_id,
        record.command.occurred_at,
    ):
        raise app.MalformedJ2ApplicationHistory(
            "Question event associations contradict application."
        )
    expected = dict(
        format="semantic-question",
        version=1,
        question_revision=question.catalog_revision,
        text=question.text,
        category=question.category.value,
        evidence_anchor=dict(
            claim_id=question.anchor.claim_id,
            revision_id=question.anchor.revision_id,
            evidence_version=question.anchor.evidence_version,
            status=question.anchor.status,
            state_version=question.anchor.state_version,
        ),
    )
    if _object(row["details_json"]) != expected:
        raise app.MalformedJ2ApplicationHistory(
            "Question payload contradicts its issuer."
        )


def _issued_obligation_id(envelope: dict) -> str | None:
    """Read a claimed issuance identity, not an observed/carried obligation.

    This fixed v1 header extraction grants no authority and deliberately does
    not decode the receipt or follow context history.
    """
    if (
        envelope.get("format") != "j2-application-receipt"
        or type(envelope.get("version")) is not int
        or envelope["version"] != 1
    ):
        return None
    node = envelope.get("record")
    fields = node.get("fields") if type(node) is dict else None
    if type(fields) is not dict or fields.get("issued_context_event_id") is None:
        return None
    node = fields.get("context_after")
    for name in ("context", "obligation", "context_id"):
        fields = node.get("fields") if type(node) is dict else None
        if type(fields) is not dict:
            return None
        node = fields.get(name)
    return node if type(node) is str else None


def _header_scope(
    envelope,
    claim_id,
    evaluation_id,
    emitted_context_event_id=None,
    obligation_ids: frozenset[str] = frozenset(),
):
    """Read only the fixed v1 command header; never dispatch from stored names."""
    if (
        envelope.get("format") != "j2-application-receipt"
        or type(envelope.get("version")) is not int
        or envelope["version"] != 1
    ):
        return False
    if _issued_obligation_id(envelope) in obligation_ids:
        return True
    try:
        record_fields = envelope["record"]["fields"]
        if type(record_fields) is not dict:
            return False
        if (
            emitted_context_event_id is not None
            and record_fields.get("issued_context_event_id") == emitted_context_event_id
        ):
            return True
        if emitted_context_event_id is not None:
            question = record_fields.get("issued_question")
            if (
                type(question) is dict
                and type(question.get("fields")) is dict
                and question["fields"].get("event_id") == emitted_context_event_id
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
    records: tuple[app.J2ApplicationRecord, ...]
    canonical: app.J2ApplicationRecord | None
    unsupported: bool


def _canonical_application(connection, duplicate):
    """Resolve the exact canonical ID, independently of inventory support."""
    event = _one(
        connection,
        "SELECT * FROM claim_events WHERE event_id=?",
        (duplicate.canonical_operation_id,),
    )
    if event is None:
        raise app.MalformedJ2ApplicationHistory(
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
        raise app.MalformedJ2ApplicationHistory(
            "Canonical event family or source associations are contradictory."
        )
    if _stamp(event["occurred_at"]) > duplicate.command.occurred_at:
        raise app.MalformedJ2ApplicationHistory(
            "Canonical operation follows its duplicate observation."
        )
    canonical = _decode_receipt(event["details_json"])
    if (
        canonical.outcome not in _ACCEPTED
        or canonical.command.evaluation_id != duplicate.command.evaluation_id
        or canonical.command.target != target
    ):
        raise app.MalformedJ2ApplicationHistory(
            "Canonical application linkage is contradictory."
        )
    _corroborate_receipt_core(connection, event, canonical)
    return canonical


def _preflight_issuance(
    connection: sqlite3.Connection, event: sqlite3.Row, envelope: dict
) -> None:
    """Known association headers precede unsupported nested catalog material."""
    if (
        envelope.get("format") != "j2-application-receipt"
        or type(envelope.get("version")) is not int
        or envelope["version"] != 1
    ):
        return
    record = envelope.get("record")
    fields = record.get("fields") if type(record) is dict else None
    command = fields.get("command") if type(fields) is dict else None
    command_fields = command.get("fields") if type(command) is dict else None
    if type(command_fields) is not dict:
        raise app.MalformedJ2ApplicationHistory(
            "Recognized receipt lacks its command header."
        )
    target = command_fields.get("target")
    coordinates = target.get("fields") if type(target) is dict else None
    if type(coordinates) is not dict or (
        command_fields.get("operation_id"),
        command_fields.get("evaluation_id"),
        coordinates.get("claim_id"),
        coordinates.get("revision_id"),
        coordinates.get("evidence_version"),
    ) != (
        event["event_id"],
        event["evaluation_id"],
        event["claim_id"],
        event["revision_id"],
        event["evidence_version"],
    ):
        raise app.MalformedJ2ApplicationHistory(
            "Receipt command header contradicts outer associations."
        )
    artifacts = [(fields.get("issued_context_event_id"), CONTEXT_ESTABLISHED)]
    question = fields.get("issued_question")
    if type(question) is dict:
        question_fields = question.get("fields")
        if type(question_fields) is dict:
            artifacts.append(
                (question_fields.get("event_id"), "CLAIM_SEMANTIC_QUESTION_RECORDED")
            )
    for identifier, kind in artifacts:
        if identifier is None:
            continue
        if type(identifier) is not str or not identifier:
            raise app.MalformedJ2ApplicationHistory(
                "Issued artifact identifier is malformed."
            )
        row = _one(
            connection, "SELECT * FROM claim_events WHERE event_id=?", (identifier,)
        )
        if row is None or (
            row["event_kind"],
            row["claim_id"],
            row["revision_id"],
            row["evidence_version"],
            row["evaluation_id"],
        ) != (
            kind,
            event["claim_id"],
            event["revision_id"],
            event["evidence_version"],
            event["evaluation_id"],
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Issued artifact has missing or contradictory associations."
            )


def _discover_application_history(
    connection,
    *,
    claim_id,
    evaluation_id,
    _defer_unsupported=False,
    _emitted_context_event_id=None,
    _origin=False,
    _obligation_id: str | None = None,
):
    """Complete relevant cross-operation core checks before unsupported return."""
    _require_snapshot(connection, validate_database=not _origin)
    app._validate_identifier(claim_id)
    app._validate_identifier(evaluation_id)
    records, unsupported = [], False
    accepted_headers: set[str] = set()
    accepted_obligations: set[str] = set()
    obligation_ids = set() if _obligation_id is None else {_obligation_id}
    envelopes = []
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
        except app.MalformedJ2ApplicationHistory:
            if outer_scope:
                raise
            continue
        # Seed identity discovery from independently scoped headers before any
        # nested unsupported value can discard an otherwise recognizable claim.
        if outer_scope or _header_scope(
            envelope,
            claim_id,
            evaluation_id,
            _emitted_context_event_id,
            frozenset(obligation_ids),
        ):
            identifier = _issued_obligation_id(envelope)
            if identifier is not None:
                obligation_ids.add(identifier)
        envelopes.append((event, envelope, outer_scope))
    for event, envelope, outer_scope in envelopes:
        if not outer_scope and not _header_scope(
            envelope,
            claim_id,
            evaluation_id,
            _emitted_context_event_id,
            frozenset(obligation_ids),
        ):
            continue
        if any(
            event[name] is None
            for name in ("evaluation_id", "revision_id", "evidence_version")
        ):
            raise app.MalformedJ2ApplicationHistory(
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
            or source["question_kind"] != "J2"
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Application event has contradictory source ownership."
            )
        if _stamp(event["occurred_at"]) < _stamp(source["started_at"]):
            raise app.MalformedJ2ApplicationHistory(
                "Application event precedes its source start/admission."
            )
        _preflight_issuance(connection, event, envelope)
        obligation_id = _issued_obligation_id(envelope)
        if _obligation_id is not None and obligation_id == _obligation_id:
            fields = envelope["record"]["fields"]
            if (
                fields.get("issued_context_event_id") != _emitted_context_event_id
                or event["claim_id"] != claim_id
            ):
                raise app.MalformedJ2ApplicationHistory(
                    "Obligation issuer contradicts its required origin context or owner."
                )
        if (
            envelope.get("format") == "j2-application-receipt"
            and type(envelope.get("version")) is int
            and envelope["version"] == 1
        ):
            fields = envelope["record"]["fields"]
            outcome = fields.get("outcome")
            if (
                type(outcome) is dict
                and outcome.get("enum") == "ApplicationOutcome"
                and outcome.get("value") in ("APPLIED", "HANDOFF")
            ):
                if event["evaluation_id"] in accepted_headers:
                    raise app.MalformedJ2ApplicationHistory(
                        "Evaluation has duplicate accepted application assertions."
                    )
                accepted_headers.add(event["evaluation_id"])
                if obligation_id is not None:
                    if obligation_id in accepted_obligations:
                        raise app.MalformedJ2ApplicationHistory(
                            "Obligation has duplicate accepted issuance assertions."
                        )
                    accepted_obligations.add(obligation_id)
        try:
            record = _decode_receipt(event["details_json"])
        except app.UnsupportedJ2ApplicationHistory:
            unsupported = True
            continue
        try:
            _corroborate_receipt_core(connection, event, record)
        except app.UnsupportedJ2ApplicationHistory:
            unsupported = True
        records.append(record)
    accepted = [r for r in records if r.outcome in _ACCEPTED]
    by_evaluation, by_transition, emitted = {}, {}, set()
    for record in accepted:
        identifier = record.command.evaluation_id
        if identifier in by_evaluation:
            raise app.MalformedJ2ApplicationHistory(
                "Evaluation has contradictory duplicate accepted applications."
            )
        by_evaluation[identifier] = record
        if record.before != record.after:
            if record.before.anchor in by_transition:
                raise app.MalformedJ2ApplicationHistory(
                    "Two applications consume the same state transition."
                )
            by_transition[record.before.anchor] = record
        if record.issued_context_event_id is not None:
            if record.issued_context_event_id in emitted:
                raise app.MalformedJ2ApplicationHistory(
                    "Context has multiple accepted issuers."
                )
            emitted.add(record.issued_context_event_id)
        if record.issued_question is not None:
            for identifier in (
                record.issued_question.event_id,
                record.context_after.context.obligation.context_id,
            ):
                if identifier in emitted:
                    raise app.MalformedJ2ApplicationHistory(
                        "Question or obligation has duplicate issuers."
                    )
                emitted.add(identifier)
    for record in records:
        if record.outcome is app.ApplicationOutcome.ALREADY_RECORDED:
            try:
                _canonical_application(connection, record)
            except app.UnsupportedJ2ApplicationHistory:
                unsupported = True
    if unsupported and not _defer_unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required application history is unsupported."
        )
    return _ApplicationInventory(
        tuple(records), by_evaluation.get(evaluation_id), unsupported
    )


def _corroborate_supported_history(
    connection: sqlite3.Connection, record: app.J2ApplicationRecord
) -> None:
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
                raise app.MalformedJ2ApplicationHistory(
                    "Historical context differs from application snapshot."
                )
        except UnsupportedClaimEvidence:
            unsupported = True
    _corroborate_source_history(connection, record)
    if unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required context history is unsupported."
        )


def _corroborate_source_history(
    connection: sqlite3.Connection, record: app.J2ApplicationRecord
) -> None:
    """Original source dependencies only; safe beneath an emitted-context bound."""
    unsupported = False
    accepted = record.outcome in _ACCEPTED
    technical = (
        accepted
        and record.context_before.context is not None
        and record.context_before.context.mode is ContextMode.NO_EMPLOYEE_ACTION
    )
    if technical:
        # Raw links remain independently enforceable with opaque admission JSON.
        stored = _one(
            connection,
            "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
            (record.command.evaluation_id,),
        )
        predecessor = _one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (record.context_before.event_id,),
        )
        if (
            stored is None
            or predecessor is None
            or stored["retry_evaluation_id"] is None
            or stored["retry_evaluation_id"] != predecessor["evaluation_id"]
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Accepted J2 recovery lacks its exact named failed witness."
            )
    execution = read_execution_provenance(
        connection, evaluation_id=record.command.evaluation_id
    )
    if execution.admission is not None and record.assessment is not None:
        admitted = execution.admission.assessment
        if (
            record.assessment.saved_j1_evaluation_id is not None
            and record.assessment.saved_j1_evaluation_id
            != execution.admission.selected_j1_evaluation_id
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Saved selected-J1 association differs from admission."
            )
        resolution = record.assessment.current_j1
        if resolution is not None:
            _corroborate_j1_observation(connection, resolution)
        if (
            record.assessment.evidence_admission_event_id is not None
            and record.assessment.evidence_admission_event_id
            != admitted.admission.event_id
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Observed evidence creator contradicts source admission."
            )
        if record.assessment.blocker is app.ApplicationBlocker.THRESHOLDS_CHANGED and (
            record.command.min_confidence,
            record.command.min_probability_margin,
        ) == (admitted.min_confidence, admitted.min_probability_margin):
            raise app.MalformedJ2ApplicationHistory(
                "Threshold-change blocker contradicts immutable thresholds."
            )
    if accepted:
        if execution.status is Status.UNSUPPORTED:
            unsupported = True
        elif execution.status is not Status.CAPTURED:
            raise app.MalformedJ2ApplicationHistory(
                "Accepted application has no guarded capture."
            )
        else:
            admission, capture = execution.admission, execution.capture
            a = admission.assessment
            if technical:
                from expense_approval._j2_application_origin import require_named_retry

                if not require_named_retry(
                    connection, admission, record.context_before
                ):
                    raise app.MalformedJ2ApplicationHistory(
                        "Accepted J2 application has no named technical recovery."
                    )
            before = (
                a.context.context.state
                if a.context
                else RevisionState(a.target_anchor, None, a.admission.counters, None)
            )
            if (
                a.question_kind != "J2"
                or a.target_anchor != record.command.target
                or before != record.before
                or capture.disposition is not None
                or capture.completed_at > record.command.occurred_at
                or record.assessment.evidence_admission_event_id != a.admission.event_id
                or record.assessment.saved_j1_evaluation_id
                != admission.selected_j1_evaluation_id
            ):
                raise app.MalformedJ2ApplicationHistory(
                    "Accepted application contradicts original source authority."
                )
            if (
                a.context.event_id if a.context else None
            ) != record.context_before.event_id:
                raise app.MalformedJ2ApplicationHistory(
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
                raise app.MalformedJ2ApplicationHistory(
                    "Saved financial observation contradicts source projections."
                )
            try:
                if capture.failure_code is not None:
                    failure = app.J2ApplicationFailure(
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
                    app.J2ApplicationFailure(error.kind, error.reason),
                )
            if record.failure != failure:
                raise app.MalformedJ2ApplicationHistory(
                    "Application failure classification contradicts capture."
                )
            if result is not None:
                if record.assessment.current_j1 != a.historical_j1:
                    raise app.MalformedJ2ApplicationHistory(
                        "Semantic application changed the saved J1 resolution."
                    )
                if (
                    record.command.min_confidence,
                    record.command.min_probability_margin,
                ) != (a.min_confidence, a.min_probability_margin):
                    raise app.MalformedJ2ApplicationHistory(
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
                    recommend_j2(
                        result=result,
                        prerequisite_j1=record.assessment.current_j1.interpreted_result,
                        context=context,
                    )
                    != record.recommendation
                ):
                    raise app.MalformedJ2ApplicationHistory(
                        "Application recommendation contradicts supported policy."
                    )
    if unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required historical application dependencies are unsupported."
        )


def _corroborate_j1_observation(connection, resolution):
    """Validate saved J1 facts without claiming historical inventory completeness."""
    from expense_approval._historical_j1_reader import _read_attempt, _read_evidence

    interval = tuple(
        _read_evidence(connection, ref.claim_id, ref.evidence_version)
        for ref in resolution.evidence_interval
    )
    if tuple(item.reference for item in interval) != resolution.evidence_interval:
        raise app.MalformedJ2ApplicationHistory("Saved J1 evidence interval differs.")
    if resolution.selected_evaluation_id is None:
        return
    row = _one(
        connection,
        "SELECT * FROM evaluations WHERE evaluation_id=?",
        (resolution.selected_evaluation_id,),
    )
    if row is None:
        raise app.MalformedJ2ApplicationHistory("Observed selected J1 is missing.")
    attempt = _read_attempt(connection, row, resolution.target_anchor)
    if attempt.source_anchor != resolution.source_anchor:
        raise app.MalformedJ2ApplicationHistory(
            "Observed selected J1 has another source."
        )
    result = resolution.interpreted_result
    if result is not None:
        if (
            result.response_json != attempt.response_json
            or result.request.input_snapshot_json != attempt.input_snapshot_json
        ):
            raise app.MalformedJ2ApplicationHistory(
                "Observed J1 interpretation differs from source."
            )
        if (
            len({item.item_name for item in interval if item.item_name is not None}) > 1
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
            raise app.MalformedJ2ApplicationHistory(
                "Saved J1 applicability crosses an input change or barrier."
            )


def _read_application(
    connection: sqlite3.Connection, *, operation_id: str
) -> app.J2ApplicationRecord:
    _require_snapshot(connection)
    _operation_id(operation_id)
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        raise LookupError("Application operation does not exist.")
    if event["event_kind"] != APPLICATION_EVENT:
        raise app.J2ApplicationConflict("Operation ID belongs to another event family.")
    if any(
        event[name] is None
        for name in ("evaluation_id", "revision_id", "evidence_version")
    ):
        raise app.MalformedJ2ApplicationHistory(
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
        except app.UnsupportedJ2ApplicationHistory:
            unsupported = True
    if unsupported:
        raise app.UnsupportedJ2ApplicationHistory(
            "Required application history is unsupported."
        )
    if record is None:
        raise app.MalformedJ2ApplicationHistory(
            "Application is missing from its inventory."
        )
    return record


def _replay_application(
    connection: sqlite3.Connection, command: app.J2ApplicationCommand
) -> app.J2ApplicationResult:
    app._exact(command, app.J2ApplicationCommand)
    record = _read_application(connection, operation_id=command.operation_id)
    if record.command != command:
        raise app.J2ApplicationConflict(
            "Operation identifies another application command."
        )
    return app.J2ApplicationResult(record, True, None)
