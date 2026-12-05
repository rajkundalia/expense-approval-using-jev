"""Guarded completion of admitted attempts; no provider or outcome transitions."""

import json
from datetime import datetime

from expense_approval._semantic_execution_codec import encode_interpretation
from expense_approval.database import UnsupportedDatabaseSchema, validate_schema
from expense_approval.evaluation_store import (
    _normalize_timestamp,
    _persist_completion,
    _require_write_transaction,
    _validate_failure_code,
    _validate_json_object,
    _validate_sqlite_json,
    get_evaluation,
)
from expense_approval.initial_admission import _one
from expense_approval.semantic_execution import (
    ExecutionCapture,
    ExecutionCaptureConflict,
    ExecutionCaptureResult,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
    encode_execution_capture,
    read_execution_provenance,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_requests import (
    _acquire_current_evidence,
    _validate_identifier,
)
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)


def _capture_completion(
    connection, *, evaluation_id, claim_id, completed_at, response_json, failure_code
):
    _require_write_transaction(connection)
    if connection.text_factory is not str:
        raise ValueError("Semantic completion requires standard text decoding.")
    _validate_identifier(evaluation_id)
    _validate_identifier(claim_id)
    stamp = _normalize_timestamp(completed_at, "Completion instant")
    instant = datetime.fromisoformat(stamp)
    if response_json is not None:
        _validate_json_object(response_json, "Response")
    if failure_code is not None:
        _validate_failure_code(failure_code)
    if (response_json is None) == (failure_code is None):
        raise ValueError("Exactly one response or failure code is required.")
    if _one(connection, "PRAGMA foreign_keys", ())[0] != 1:
        raise ValueError("Semantic completion requires foreign-key enforcement.")
    if validate_schema(connection) != 2:
        raise UnsupportedDatabaseSchema("Semantic completion requires schema v2.")
    if response_json is not None:
        _validate_sqlite_json(connection, response_json, "Response")
    existing = get_evaluation(connection, evaluation_id)
    if existing is None:
        raise LookupError("Evaluation does not exist.")
    if existing["claim_id"] != claim_id:
        raise ExecutionCaptureConflict("Evaluation belongs to another claim.")
    history = read_execution_provenance(connection, evaluation_id=evaluation_id)
    if history.status is Status.UNSUPPORTED:
        raise UnsupportedExecutionProvenance(
            "Capture requires supported execution provenance."
        )
    if history.status in (Status.ABSENT, Status.COMPLETED_UNATTESTED):
        raise ExecutionCaptureConflict(
            "Capture cannot certify legacy or completed-unattested history."
        )
    admission = history.admission
    if history.status is Status.CAPTURED:
        capture = history.capture
        if (
            capture.completed_at != instant
            or capture.response_json != response_json
            or capture.failure_code != failure_code
        ):
            raise ExecutionCaptureConflict(
                "Evaluation has a different guarded completion."
            )
        return ExecutionCaptureResult(admission, capture, replayed=True)
    if instant < admission.admitted_at:
        raise ValueError("Completion precedes execution admission.")

    observed = _acquire_current_evidence(connection, claim_id=claim_id).anchor
    target = admission.assessment.target_anchor
    if (
        observed.evidence_version < target.evidence_version
        or observed.state_version < target.state_version
    ):
        raise MalformedExecutionProvenance(
            "Current completion coordinates precede admission."
        )
    disposition = None if observed == target else "STALE"
    error_json = (
        json.dumps({"code": failure_code}, separators=(",", ":"))
        if failure_code is not None
        else None
    )
    connection.execute("SAVEPOINT semantic_execution_completion")
    try:
        _persist_completion(
            connection,
            existing,
            timestamp=stamp,
            response_json=response_json,
            error_json=error_json,
            disposition=disposition,
        )
        interpretation = None
        if failure_code is None:
            a = admission.assessment
            try:
                findings = InterpretedChoice(
                    request=a.request,
                    response_json=response_json,
                    min_confidence=a.min_confidence,
                    min_probability_margin=a.min_probability_margin,
                )
            except ResponseInterpretationError as error:
                findings = error
            interpretation = encode_interpretation(findings)
        capture = ExecutionCapture(
            evaluation_id,
            claim_id,
            instant,
            response_json,
            failure_code,
            disposition,
            observed,
            "j1-j2-choice-v1" if failure_code is None else None,
            interpretation,
        )
        # Construct the provisional result before release so value-contract
        # failures cannot leave a half-persisted completion with caller work.
        result = ExecutionCaptureResult(admission, capture)
        document = encode_execution_capture(capture)
        values = (evaluation_id, claim_id, stamp, document)
        connection.execute(
            "INSERT INTO semantic_execution_captures "
            "(evaluation_id,claim_id,completed_at,capture_json) VALUES (?,?,?,?)",
            values,
        )
        stored = _one(
            connection,
            "SELECT * FROM semantic_execution_captures WHERE evaluation_id=?",
            (evaluation_id,),
        )
        if stored is None or tuple(stored) != values:
            raise RuntimeError("Capture insertion did not preserve the exact record.")
        connection.execute("RELEASE SAVEPOINT semantic_execution_completion")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK TO SAVEPOINT semantic_execution_completion")
            connection.execute("RELEASE SAVEPOINT semantic_execution_completion")
        raise
    return result
