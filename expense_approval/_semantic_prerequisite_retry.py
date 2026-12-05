"""Named retry witness facts only; no retry selection or provider coordination."""

import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import InvalidOperation

from expense_approval import semantic_requests as requests
from expense_approval._historical_j1_reader import _json_object
from expense_approval._semantic_prerequisite_reader import _CurrentPrerequisiteEvidence
from expense_approval.evaluation_store import _stored_timestamp, _validate_failure_code
from expense_approval.initial_admission import _members, _one
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteReason,
    PrerequisiteRetryReference,
)
from expense_approval.semantic_requests import (
    ConstructedRequest,
    EvidenceAnchor,
    _validate_identifier,
    _validate_request_text,
    _validate_text_pairs,
)
from expense_approval.semantic_responses import (
    ResponseInterpretationError,
    interpret_semantic_response,
)
from expense_approval.settings import Settings


@dataclass(frozen=True, slots=True, repr=False)
class _RetryMetadata:
    """Examined row assertions, not corroborated request/source provenance."""

    source_anchor: EvidenceAnchor
    completed_at: datetime | None
    write_disposition: str | None
    failure_code: str | None


@dataclass(frozen=True, slots=True, repr=False)
class _RetryWitness:
    evaluation_id: str
    reference: PrerequisiteRetryReference | None
    reason: PrerequisiteReason | None
    metadata: _RetryMetadata | None = None


def _retry_request(row, source, current):
    envelope = _json_object(row["input_snapshot_json"])
    if envelope.get("format") != "jev-evaluation-input":
        return None
    if type(envelope.get("version")) is not int:
        raise ValueError("Invalid recognized retry snapshot version.")
    if envelope["version"] != 1:
        return None
    _members(
        envelope,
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
        envelope["anchor"],
        ("claim_id", "revision_id", "evidence_version", "status", "state_version"),
    )
    if (
        EvidenceAnchor(**envelope["anchor"]) != source
        or envelope["question_kind"] != row["question_kind"]
        or envelope["question_revision"] != row["question_revision"]
        or envelope["selected_category"] != current.selected_category.value
    ):
        raise ValueError("Retry snapshot contradicts evaluation/evidence associations.")
    material = envelope["request"]
    _members(material, ("model", "state", "questions"))
    if material["model"] != row["model_version"]:
        raise ValueError("Retry model metadata contradicts its snapshot.")
    kind = row["question_kind"]
    names = (
        ("invoice_item_name",)
        if kind == "J1"
        else ("invoice_item_name", "policy_category", "employee_justification")
    )
    _members(material["state"], names)
    state = tuple((name, material["state"][name]) for name in names)
    _validate_text_pairs(state)
    expected = {
        "invoice_item_name": current.item_name,
        "policy_category": current.selected_category.value,
        "employee_justification": current.justification,
    }
    for name, value in state:
        if expected[name] is not None and value != expected[name]:
            raise ValueError(
                "Retry input contradicts available current accepted evidence."
            )
    questions = material["questions"]
    if type(questions) is not dict or len(questions) != 1:
        raise ValueError("Retry snapshot must contain exactly one question.")
    question_name, question = next(iter(questions.items()))
    _validate_request_text(question_name)
    _members(question, ("type", "instructions", "criteria"))
    if question["type"] != "choice" or type(question["criteria"]) is not dict:
        raise ValueError("Retry snapshot requires a Choice question.")
    _validate_request_text(question["instructions"])
    criteria = tuple(question["criteria"].items())
    _validate_text_pairs(criteria)
    return state, question_name, question["instructions"], criteria


def _match_retry_request(row, source, current, material):
    """Application definitions/construction stay outside history translation."""
    if material is None:
        return None, False
    state, question_name, stored_instructions, criteria = material
    if row["question_kind"] == "J1":
        requests._validate_j1_definition()
        revision, name, instructions, definitions = (
            requests._J1_QUESTION_REVISION,
            requests._J1_QUESTION_NAME,
            requests._J1_INSTRUCTIONS,
            requests._J1_CRITERIA,
        )
    else:
        instructions = requests._j2_instructions(current.selected_category)
        revision, name, definitions = (
            requests._J2_QUESTION_REVISION,
            requests._J2_QUESTION_NAME,
            requests._J2_CRITERIA,
        )
    if (
        row["model_version"] != requests._MODEL_VERSION
        or row["question_revision"] != revision
    ):
        return None, True
    if (
        question_name != name
        or stored_instructions != instructions
        or criteria != definitions
    ):
        raise MalformedSemanticPrerequisiteHistory(
            "Recognized retry profile contradicts its fixed definition."
        )
    return ConstructedRequest(
        source,
        current.selected_category,
        row["question_kind"],
        revision,
        requests._MODEL_VERSION,
        name,
        instructions,
        state,
        criteria,
    ), False


def _retry_structure(row, current):
    for field in (
        "evaluation_id",
        "evaluation_run_id",
        "question_revision",
        "model_version",
    ):
        _validate_identifier(row[field])
    source = EvidenceAnchor(
        current.anchor.claim_id,
        current.anchor.revision_id,
        row["evidence_version"],
        row["expected_status"],
        row["expected_state_version"],
    )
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
            raise ValueError("Unfinished retry witness carries completion material.")
    else:
        completed = datetime.fromisoformat(_stored_timestamp(row["completed_at"]))
        if completed < started or (response is None) == (error is None):
            raise ValueError("Impossible retry completion structure.")
        if response is not None and type(response) is not str:
            raise TypeError("Retry response must be stored as text.")
        if error is not None:
            failure = _json_object(error)
            _members(failure, ("code",))
            failure_code = _validate_failure_code(failure["code"])
    reference = PrerequisiteRetryReference(
        row["evaluation_id"],
        source,
        row["question_kind"],
        row["question_revision"],
        row["model_version"],
        started,
        completed,
        disposition,
    )
    material = _retry_request(row, source, current)
    return reference, material, failure_code


def _read_retry_witness(
    connection: sqlite3.Connection,
    *,
    current: _CurrentPrerequisiteEvidence,
    question_kind: str,
    evaluation_id: str,
    settings: Settings,
) -> _RetryWitness:
    """Inspect only the caller-named witness; later successes do not supersede it.

    The caller first establishes the consistent snapshot and current evidence.
    Recorded lifecycle coordinates are persistence assertions, not independent
    proof that the old inference was admitted or authorized.
    """
    row = _one(
        connection, "SELECT * FROM evaluations WHERE evaluation_id=?", (evaluation_id,)
    )
    if row is None:
        return _RetryWitness(
            evaluation_id, None, PrerequisiteReason.RETRY_WITNESS_NOT_FOUND
        )
    if (
        row["claim_id"] != current.anchor.claim_id
        or row["question_kind"] != question_kind
        or row["evidence_version"] != current.anchor.evidence_version
        or row["expected_state_version"] > current.anchor.state_version
    ):
        return _RetryWitness(
            evaluation_id, None, PrerequisiteReason.RETRY_TARGET_MISMATCH
        )
    try:
        reference, material, failure_code = _retry_structure(row, current)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise MalformedSemanticPrerequisiteHistory(
            "Malformed or contradictory named retry witness."
        ) from None
    request, incompatible = _match_retry_request(
        row, reference.source_anchor, current, material
    )
    metadata = _RetryMetadata(
        reference.source_anchor,
        reference.completed_at,
        reference.write_disposition,
        failure_code,
    )
    if reference.write_disposition == "STALE":
        reason = PrerequisiteReason.RETRY_STALE
    elif (
        reference.write_disposition == "DIAGNOSTIC"
        or reference.source_anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW")
    ):
        reason = PrerequisiteReason.RETRY_ROLE_INELIGIBLE
    elif reference.completed_at is None:
        reason = PrerequisiteReason.RETRY_NOT_TECHNICAL_FAILURE
    elif incompatible:
        reason = PrerequisiteReason.RETRY_PROFILE_INCOMPATIBLE
    elif request is None:
        reason = PrerequisiteReason.RETRY_SNAPSHOT_UNSUPPORTED
    elif failure_code is not None:
        reference = replace(
            reference, failure_kind="RECORDED_FAILURE", failure_reason=failure_code
        )
        reason = None
    else:
        try:
            interpret_semantic_response(
                request=request, response_json=row["response_json"], settings=settings
            )
        except ResponseInterpretationError as failure:
            reference = replace(
                reference, failure_kind=failure.kind, failure_reason=failure.reason
            )
            reason = None
        else:
            reason = PrerequisiteReason.RETRY_NOT_TECHNICAL_FAILURE
    return _RetryWitness(
        evaluation_id, reference if request is not None else None, reason, metadata
    )
