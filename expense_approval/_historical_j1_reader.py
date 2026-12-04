"""Snapshot corroboration and complete accepted-interval acquisition.

Historical expected status/state are trusted persistence assertions, checked for
domain and internal agreement. Accepted revision associations and captured J1
fields are independently corroborated. No inference/admission authority is proved.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from expense_approval.claim_input import ReimbursementCategory
from expense_approval.evaluation_store import (
    _reject_json_constant,
    _stored_timestamp,
    _unique_object,
    _validate_failure_code,
)
from expense_approval.historical_j1 import (
    J1EvidenceReference,
    MalformedHistoricalJ1History,
    TargetAnchorConflict,
)
from expense_approval.initial_admission import _capture, _members
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    MalformedClaimEvidence,
    UnsupportedClaimEvidence,
    _acquire_current_evidence,
    _extract_required_text,
    _validate_identifier,
    _validate_request_text,
    _validate_text_pairs,
)


@dataclass(frozen=True, slots=True, repr=False)
class _J1Evidence:
    reference: J1EvidenceReference
    action_kind: str
    selected_category: ReimbursementCategory
    item_name: str | None
    captured_category: ReimbursementCategory | None

    @property
    def supported(self) -> bool:
        return self.item_name is not None and self.captured_category is not None


@dataclass(frozen=True, slots=True, repr=False)
class _J1RequestSnapshot:
    """Structurally supported snapshot; profile compatibility is not assessed."""

    anchor: EvidenceAnchor
    selected_category: ReimbursementCategory
    question_revision: str
    model_version: str
    question_name: str
    instructions: str
    item_name: str
    criteria: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True, repr=False)
class _J1Attempt:
    evaluation_id: str
    evaluation_run_id: str
    source_anchor: EvidenceAnchor
    question_revision: str
    model_version: str
    started_at: datetime
    completed_at: datetime | None
    response_json: str | None
    failure_code: str | None
    write_disposition: str | None
    input_snapshot_json: str
    snapshot: _J1RequestSnapshot | None
    evidence: _J1Evidence


@dataclass(frozen=True, slots=True, repr=False)
class _J1HistorySnapshot:
    target_anchor: EvidenceAnchor
    target_evidence: _J1Evidence
    attempts: tuple[_J1Attempt, ...]
    evidence_interval: tuple[_J1Evidence, ...]


def _json_object(text: str) -> dict[str, Any]:
    if type(text) is not str:
        raise TypeError("Stored JSON must be text.")
    text.encode("utf-8")
    # Preserve existing opaque-storage numeric range without float overflow or
    # the interpreter's integer-string conversion limit. Known integers remain
    # exact built-in integers; JSON floating values cannot masquerade as versions.
    value = json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
        parse_int=lambda token: int(Decimal(token)),
        parse_float=Decimal,
    )
    if type(value) is not dict:
        raise ValueError("Stored envelope must be an object.")
    return value


def _one(
    connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]
) -> sqlite3.Row | None:
    with closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, params).fetchone()


def _read_evidence(
    connection: sqlite3.Connection, claim_id: str, version: int
) -> _J1Evidence:
    row = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (claim_id, version),
    )
    if (
        row is None
        or row["claim_id"] != claim_id
        or type(row["evidence_version"]) is not int
        or row["evidence_version"] != version
        or row["disposition"] != "ACCEPTED"
    ):
        raise ValueError("Missing or contradictory accepted source evidence.")
    reference = J1EvidenceReference(claim_id, row["revision_id"], version)
    _validate_identifier(row["action_kind"])
    category = ReimbursementCategory(row["reimbursement_category"])
    envelope = _json_object(row["raw_evidence_json"])
    if envelope.get("format") != "raw-evidence":
        return _J1Evidence(reference, row["action_kind"], category, None, None)
    _members(envelope, ("format", "version", "value"))
    if type(envelope["version"]) is not int:
        raise ValueError("Invalid raw evidence version.")
    if envelope["version"] != 1:
        return _J1Evidence(reference, row["action_kind"], category, None, None)
    _capture(row["raw_evidence_json"])
    entries = envelope["value"]["entries"]
    fields = {name: node for name, node in entries if type(name) is str}
    opaque_keys = any(type(name) is not str for name, _ in entries)
    values: dict[str, str | None] = {}
    # Do not stop at an unsupported item: a category contradiction must still
    # raise, and vice versa. No surrounding unrelated value is reconstructed.
    for name in ("invoice_item_name", "reimbursement_category"):
        if name not in fields:
            if not opaque_keys:
                raise ValueError("Accepted evidence is missing a required J1 field.")
            values[name] = None
            continue
        try:
            values[name] = _extract_required_text(fields[name], name="J1 field")
        except UnsupportedClaimEvidence:
            values[name] = None
    captured_category = None
    if values["reimbursement_category"] is not None:
        captured_category = ReimbursementCategory(values["reimbursement_category"])
        if captured_category is not category:
            raise ValueError("Captured category contradicts accepted projection.")
    return _J1Evidence(
        reference,
        row["action_kind"],
        category,
        values["invoice_item_name"],
        captured_category,
    )


def _read_request_snapshot(
    text: str, row: sqlite3.Row, source: EvidenceAnchor, evidence: _J1Evidence
) -> _J1RequestSnapshot | None:
    value = _json_object(text)
    if value.get("format") != "jev-evaluation-input":
        return None
    if type(value.get("version")) is not int:
        raise ValueError("Invalid recognized request snapshot version.")
    if value["version"] != 1:
        return None
    _members(
        value,
        (
            "format",
            "version",
            "anchor",
            "selected_category",
            "question_kind",
            "question_revision",
            "request",
        ),
    )
    _members(
        value["anchor"],
        ("claim_id", "revision_id", "evidence_version", "status", "state_version"),
    )
    anchor = EvidenceAnchor(**value["anchor"])
    category = ReimbursementCategory(value["selected_category"])
    if (
        anchor != source
        or value["question_kind"] != "J1"
        or value["question_revision"] != row["question_revision"]
        or category is not evidence.selected_category
    ):
        raise ValueError("Request snapshot contradicts evaluation/evidence metadata.")
    request = value["request"]
    _members(request, ("model", "state", "questions"))
    if request["model"] != row["model_version"]:
        raise ValueError("Request model contradicts evaluation metadata.")
    _members(request["state"], ("invoice_item_name",))
    item = request["state"]["invoice_item_name"]
    _validate_request_text(item)
    if evidence.item_name is not None and item != evidence.item_name:
        raise ValueError("Request item contradicts captured source evidence.")
    questions = request["questions"]
    if type(questions) is not dict or len(questions) != 1:
        raise ValueError("J1 snapshot must contain one question.")
    question_name, question = next(iter(questions.items()))
    _validate_request_text(question_name)
    _members(question, ("type", "instructions", "criteria"))
    if question["type"] != "choice":
        raise ValueError("J1 request must contain a Choice question.")
    _validate_request_text(question["instructions"])
    if type(question["criteria"]) is not dict:
        raise ValueError("Question criteria must be an object.")
    criteria = tuple(question["criteria"].items())
    _validate_text_pairs(criteria)
    return _J1RequestSnapshot(
        anchor,
        category,
        value["question_revision"],
        request["model"],
        question_name,
        question["instructions"],
        item,
        criteria,
    )


def _read_attempt(
    connection: sqlite3.Connection, row: sqlite3.Row, target: EvidenceAnchor
) -> _J1Attempt:
    for name in (
        "evaluation_id",
        "evaluation_run_id",
        "question_revision",
        "model_version",
    ):
        _validate_identifier(row[name])
    if row["claim_id"] != target.claim_id or row["question_kind"] != "J1":
        raise ValueError("Attempt contradicts candidate scope.")
    evidence = _read_evidence(connection, row["claim_id"], row["evidence_version"])
    source = EvidenceAnchor(
        row["claim_id"],
        evidence.reference.revision_id,
        row["evidence_version"],
        row["expected_status"],
        row["expected_state_version"],
    )
    if (
        source.evidence_version > target.evidence_version
        or source.state_version > target.state_version
    ):
        raise ValueError("Attempt exceeds target coordinates.")
    started = datetime.fromisoformat(_stored_timestamp(row["started_at"]))
    completed = None
    response, error, disposition = (
        row["response_json"],
        row["error_json"],
        row["write_disposition"],
    )
    failure_code = None
    if row["completed_at"] is None:
        if response is not None or error is not None or disposition is not None:
            raise ValueError("Unfinished attempt contains completion material.")
    else:
        completed = datetime.fromisoformat(_stored_timestamp(row["completed_at"]))
        if completed < started or (response is None) == (error is None):
            raise ValueError("Impossible evaluation completion structure.")
        # Provider response parsing is deliberately deferred: INVALID/UNSUPPORTED
        # response content belongs to the interpreter, not history corruption.
        if response is not None and type(response) is not str:
            raise TypeError("Stored response must be text.")
        if error is not None:
            failure = _json_object(error)
            _members(failure, ("code",))
            failure_code = _validate_failure_code(failure["code"])
        if disposition is not None and disposition not in (
            "APPLIED",
            "STALE",
            "DIAGNOSTIC",
        ):
            raise ValueError("Unknown evaluation disposition.")
    snapshot = _read_request_snapshot(row["input_snapshot_json"], row, source, evidence)
    return _J1Attempt(
        row["evaluation_id"],
        row["evaluation_run_id"],
        source,
        row["question_revision"],
        row["model_version"],
        started,
        completed,
        response,
        failure_code,
        disposition,
        row["input_snapshot_json"],
        snapshot,
        evidence,
    )


def _read_history(
    connection: sqlite3.Connection, *, target: EvidenceAnchor
) -> _J1HistorySnapshot:
    """Read/corroborate all required intervals without selecting or resolving.

    Use connect_database() inside a caller-owned transaction (a deferred read
    transaction suffices). Preserve settings, transaction ownership and pending
    caller writes. Results are snapshot observations, not committed authority.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("History reading requires a SQLite connection.")
    if connection.text_factory is not str or not connection.in_transaction:
        raise ValueError(
            "History reading requires standard text decoding and a caller-owned transaction."
        )
    if type(target) is not EvidenceAnchor:
        raise TypeError("Target requires an EvidenceAnchor.")
    try:
        acquired = _acquire_current_evidence(connection, claim_id=target.claim_id)
    except MalformedClaimEvidence:
        raise MalformedHistoricalJ1History(
            "Malformed current accepted evidence."
        ) from None
    if acquired.anchor != target:
        raise TargetAnchorConflict("Target differs from the current snapshot anchor.")
    try:
        target_evidence = _read_evidence(
            connection, target.claim_id, target.evidence_version
        )
        with closing(connection.cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            rows = cursor.execute(
                """SELECT * FROM evaluations WHERE claim_id=? AND question_kind='J1'
                AND evidence_version<=? AND expected_state_version<=?
                ORDER BY evaluation_id""",
                (target.claim_id, target.evidence_version, target.state_version),
            ).fetchall()
        # Identifier order is inventory order only. No candidate precedence,
        # continuity decision, profile comparison or reliability assessment here.
        attempts = tuple(_read_attempt(connection, row, target) for row in rows)
        first_version = min(
            (attempt.source_anchor.evidence_version for attempt in attempts),
            default=target.evidence_version,
        )
        # Read every required accepted version, including intervals of attempts
        # that will later be excluded. Unsupported fields and known changes must
        # never conceal a missing version or another recognized contradiction.
        interval = tuple(
            _read_evidence(connection, target.claim_id, version)
            for version in range(first_version, target.evidence_version + 1)
        )
        if interval[-1] != target_evidence or any(
            interval[attempt.source_anchor.evidence_version - first_version]
            != attempt.evidence
            for attempt in attempts
        ):
            raise ValueError("Accepted interval contradicts corroborated endpoints.")
        return _J1HistorySnapshot(target, target_evidence, attempts, interval)
    # Translate recognized validation failures only. Unexpected resource/internal
    # failures propagate unchanged; they do not establish history corruption.
    except (
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
    ):
        raise MalformedHistoricalJ1History(
            "Malformed or contradictory historical J1 records."
        ) from None
