"""One explicit semantic attempt, from committed admission to committed capture."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from expense_approval.clock import utc_now
from expense_approval.database import write_transaction
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome,
    ExecutionAdmissionResult,
    ExecutionCapture,
    admit_semantic_execution,
    capture_semantic_completion,
    read_execution_provenance,
)
from expense_approval.semantic_provider import JevProvider
from expense_approval.semantic_requests import EvidenceAnchor
from expense_approval.settings import Settings


@dataclass(frozen=True, slots=True, repr=False)
class SemanticAttemptResult:
    """Admission result and optional durable capture; replay never dispatches.

    A blocked admission has no capture. A replay returns its existing capture,
    if any; admission-only history is not resumed or reconciled.
    """

    admission_result: ExecutionAdmissionResult
    capture: ExecutionCapture | None = None


def execute_semantic_attempt(
    connection: sqlite3.Connection,
    *,
    evaluation_id: str,
    evaluation_run_id: str,
    target: EvidenceAnchor,
    question_kind: Literal["J1", "J2"],
    settings: Settings,
    admitted_at: datetime,
    retry_evaluation_id: str | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> SemanticAttemptResult:
    """Own two short transactions around one provider invocation.

    Use the repository's explicit-transaction connection exclusively during this
    synchronous operation. Active caller transactions are rejected untouched.
    Only a newly committed admission permits dispatch. No outcome is applied,
    and unexpected failures never trigger another call or fabricate completion.
    """
    if connection.in_transaction:
        raise ValueError(
            "Semantic runtime owns its transactions; nesting is prohibited."
        )
    if (
        connection.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
        or connection.isolation_level is not None
    ):
        raise ValueError("Use the explicit-transaction connection convention.")

    # Configuration is validated before creating any attempt. Client preparation
    # does not dispatch; even historical replay requires valid configuration.
    with JevProvider(settings) as provider:
        with write_transaction(connection):
            admission = admit_semantic_execution(
                connection,
                evaluation_id=evaluation_id,
                evaluation_run_id=evaluation_run_id,
                target=target,
                question_kind=question_kind,
                settings=settings,
                admitted_at=admitted_at,
                retry_evaluation_id=retry_evaluation_id,
            )
            saved_capture = None
            if admission.replayed:
                saved_capture = read_execution_provenance(
                    connection, evaluation_id=evaluation_id
                ).capture

        if admission.outcome is ExecutionAdmissionOutcome.BLOCKED or admission.replayed:
            return SemanticAttemptResult(admission, saved_capture)

        observed = provider.invoke(admission.admission.assessment.request)
        completed_at = clock()
        with write_transaction(connection):
            completion = capture_semantic_completion(
                connection,
                evaluation_id=evaluation_id,
                claim_id=target.claim_id,
                completed_at=completed_at,
                response_json=observed.response_json,
                failure_code=observed.failure_code,
            )
        return SemanticAttemptResult(admission, completion.capture)
