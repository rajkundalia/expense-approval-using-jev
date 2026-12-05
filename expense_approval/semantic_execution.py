"""Admission-bound execution persistence and historical provenance.

Local construction proves value consistency, never database origin, actual
dispatch, provider authenticity, current eligibility or outcome authority.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from expense_approval._revision_admission_replay import _IDENTITY, _identity
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.clock import business_date
from expense_approval.evaluation_store import (
    _normalize_timestamp,
    _validate_failure_code,
    _validate_json_object,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    SemanticPrerequisiteAssessment,
)
from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier
from expense_approval.semantic_responses import _settings_threshold
from expense_approval.settings import Settings
from expense_approval.validation import parse_money, validate_invoice_date


class ExecutionCompletionRequired(ValueError):
    """An admitted evaluation can only complete through guarded capture."""


class MalformedExecutionProvenance(ValueError):
    """Recognized execution history is malformed or contradictory."""


class UnsupportedExecutionProvenance(ValueError):
    """A required document or interpretation revision is not supported."""


class ExecutionProvenanceStatus(StrEnum):
    ABSENT = "ABSENT"
    ADMITTED_ONLY = "ADMITTED_ONLY"
    COMPLETED_UNATTESTED = "COMPLETED_UNATTESTED"
    CAPTURED = "CAPTURED"
    UNSUPPORTED = "UNSUPPORTED"


class ExecutionAdmissionConflict(ValueError):
    """An evaluation ID already belongs to a different or legacy operation."""


class ExecutionCaptureConflict(ValueError):
    """Completion conflicts with its owner, history or exact recorded inputs."""


class ExecutionAdmissionOutcome(StrEnum):
    ADMITTED = "ADMITTED"
    BLOCKED = "BLOCKED"


class ExecutionAdmissionBlocker(StrEnum):
    PREREQUISITES_NOT_MET = "PREREQUISITES_NOT_MET"
    J1_EXECUTION_PROVENANCE_UNPROVEN = "J1_EXECUTION_PROVENANCE_UNPROVEN"
    J1_EXECUTION_PROVENANCE_UNSUPPORTED = "J1_EXECUTION_PROVENANCE_UNSUPPORTED"


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionEvidence:
    identity: tuple[str, str, str, str]
    invoice_date: date
    category: ReimbursementCategory
    invoice_item_amount: Decimal
    requested_reimbursement: Decimal
    original_submitted_at: datetime
    original_submission_date: date

    def __post_init__(self):
        if type(self.identity) is not tuple or len(self.identity) != 4:
            raise TypeError("Execution identity requires four immutable components.")
        _identity(dict(zip(_IDENTITY, self.identity, strict=True)))
        if type(self.category) is not ReimbursementCategory:
            raise TypeError("Execution category requires its enum.")
        if any(
            type(v) is not date
            for v in (self.invoice_date, self.original_submission_date)
        ):
            raise TypeError("Execution dates require dates.")
        _normalize_timestamp(self.original_submitted_at, "Original submission")
        if (
            business_date(lambda: self.original_submitted_at)
            != self.original_submission_date
        ):
            raise ValueError("Original submission date disagrees with its instant.")
        for value in (self.invoice_item_amount, self.requested_reimbursement):
            if type(value) is not Decimal:
                raise TypeError("Execution money requires Decimal values.")
            parse_money(value)
        if self.requested_reimbursement > self.invoice_item_amount:
            raise ValueError("Execution request exceeds its item amount.")
        validate_invoice_date(self.invoice_date, self.original_submission_date)


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionAdmission:
    evaluation_id: str
    evaluation_run_id: str
    admitted_at: datetime
    assessment: SemanticPrerequisiteAssessment
    evidence: ExecutionEvidence
    selected_j1_evaluation_id: str | None

    def __post_init__(self):
        _validate_identifier(self.evaluation_id)
        _validate_identifier(self.evaluation_run_id)
        _normalize_timestamp(self.admitted_at, "Admission instant")
        if type(self.assessment) is not SemanticPrerequisiteAssessment:
            raise TypeError("Execution admission requires its exact assessment.")
        if self.assessment.outcome is not PrerequisiteOutcome.ELIGIBLE:
            raise ValueError("Execution admission requires an eligible assessment.")
        if type(self.evidence) is not ExecutionEvidence:
            raise TypeError("Execution admission requires its evidence projections.")
        a, e = self.assessment, self.evidence
        for name in ("min_confidence", "min_probability_margin"):
            threshold = getattr(a, name)
            if _settings_threshold(float(threshold), name) != threshold:
                raise ValueError(
                    "Execution thresholds must retain effective Settings values."
                )
        if (
            a.request.selected_category != e.category
            or a.allowance.requested != e.requested_reimbursement
            or a.admission.original_submitted_at != e.original_submitted_at
            or a.admission.original_submission_date != e.original_submission_date
        ):
            raise ValueError("Execution projections contradict assessment.")
        if a.retry_evaluation_id == self.evaluation_id:
            raise ValueError("An evaluation cannot retry itself.")
        selected = a.historical_j1.selected_evaluation_id if a.historical_j1 else None
        if self.selected_j1_evaluation_id != selected:
            raise ValueError("Selected J1 differs from the assessment.")


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionAdmissionResult:
    outcome: ExecutionAdmissionOutcome
    assessment: SemanticPrerequisiteAssessment
    admission: ExecutionAdmission | None = None
    blocker: ExecutionAdmissionBlocker | None = None
    replayed: bool = False

    def __post_init__(self):
        if type(self.outcome) is not ExecutionAdmissionOutcome:
            raise TypeError("Admission outcome requires its enum.")
        if type(self.assessment) is not SemanticPrerequisiteAssessment:
            raise TypeError("Admission result requires its exact assessment.")
        if type(self.replayed) is not bool:
            raise TypeError("Replay marker requires a boolean.")
        if self.outcome is ExecutionAdmissionOutcome.ADMITTED:
            if (
                type(self.admission) is not ExecutionAdmission
                or self.admission.assessment != self.assessment
                or self.blocker is not None
            ):
                raise ValueError("Admitted result requires its original record.")
        else:
            if (
                self.admission is not None
                or type(self.blocker) is not ExecutionAdmissionBlocker
                or self.replayed
            ):
                raise ValueError("Blocked result cannot retain admission or replay.")
            prerequisite_blocked = (
                self.assessment.outcome is not PrerequisiteOutcome.ELIGIBLE
            )
            if prerequisite_blocked != (
                self.blocker is ExecutionAdmissionBlocker.PREREQUISITES_NOT_MET
            ):
                raise ValueError("Blocker contradicts prerequisite findings.")
            if not prerequisite_blocked and self.assessment.question_kind != "J2":
                raise ValueError("Execution J1 gate requires a J2 assessment.")


def admit_semantic_execution(
    connection: sqlite3.Connection,
    *,
    evaluation_id: str,
    evaluation_run_id: str,
    target: EvidenceAnchor,
    question_kind: Literal["J1", "J2"],
    settings: Settings,
    admitted_at: datetime,
    retry_evaluation_id: str | None = None,
) -> ExecutionAdmissionResult:
    """Assess and atomically admit an attempt in caller-owned BEGIN IMMEDIATE.

    Requires standard text decoding, enforced foreign keys and supported v2.
    Results remain provisional until outer commit. Blockers create no records.
    Replay returns corroborated history before current-state checks and grants
    no new dispatch authority. No provider call or claim mutation occurs.
    """
    from expense_approval._semantic_execution_admission import _admit_execution

    return _admit_execution(
        connection,
        evaluation_id=evaluation_id,
        evaluation_run_id=evaluation_run_id,
        target=target,
        question_kind=question_kind,
        settings=settings,
        admitted_at=admitted_at,
        retry_evaluation_id=retry_evaluation_id,
    )


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCapture:
    evaluation_id: str
    claim_id: str
    completed_at: datetime
    response_json: str | None
    failure_code: str | None
    disposition: str | None
    observed_anchor: EvidenceAnchor
    interpretation_revision: str | None
    interpretation_json: str | None

    def __post_init__(self):
        from expense_approval._semantic_execution_codec import _object

        _validate_identifier(self.evaluation_id)
        _validate_identifier(self.claim_id)
        _normalize_timestamp(self.completed_at, "Completion instant")
        if (
            type(self.observed_anchor) is not EvidenceAnchor
            or self.observed_anchor.claim_id != self.claim_id
        ):
            raise ValueError("Capture observation has a different owner.")
        if self.disposition not in (None, "STALE"):
            raise ValueError("Execution captures cannot apply or diagnose outcomes.")
        if (self.response_json is None) == (self.failure_code is None):
            raise ValueError("Capture requires exactly one result channel.")
        if self.failure_code is not None:
            _validate_failure_code(self.failure_code)
            if (
                self.interpretation_revision is not None
                or self.interpretation_json is not None
            ):
                raise ValueError("Failure captures have no semantic interpretation.")
        else:
            # Response text is opaque transport material, not typed provenance.
            # Retain numeric tokens without Python integer-conversion limits;
            # semantic numeric limits belong to the controlled interpreter.
            if type(self.response_json) is not str:
                raise TypeError("Capture response requires built-in text.")
            _validate_json_object(self.response_json, "Response")
            _validate_identifier(self.interpretation_revision)
            _object(self.interpretation_json)


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionCaptureResult:
    """Original admission and capture; provisional until caller commit.

    Historical replay grants no dispatch or outcome-application authority.
    """

    admission: ExecutionAdmission
    capture: ExecutionCapture
    replayed: bool = False

    def __post_init__(self):
        if (
            type(self.admission) is not ExecutionAdmission
            or type(self.capture) is not ExecutionCapture
        ):
            raise TypeError("Capture result requires exact execution records.")
        if type(self.replayed) is not bool:
            raise TypeError("Replay marker requires a boolean.")
        target = self.admission.assessment.target_anchor
        if (
            self.capture.evaluation_id != self.admission.evaluation_id
            or self.capture.claim_id != target.claim_id
            or self.capture.completed_at < self.admission.admitted_at
            or self.capture.observed_anchor.evidence_version < target.evidence_version
            or self.capture.observed_anchor.state_version < target.state_version
            or self.capture.disposition
            != (None if self.capture.observed_anchor == target else "STALE")
        ):
            raise ValueError("Capture result contradicts its admission.")


def capture_semantic_completion(
    connection: sqlite3.Connection,
    *,
    evaluation_id: str,
    claim_id: str,
    completed_at: datetime,
    response_json: str | None,
    failure_code: str | None,
) -> ExecutionCaptureResult:
    """Atomically capture completion in a short caller-owned BEGIN IMMEDIATE.

    Requires supported v2, standard text decoding and enforced foreign keys.
    The trusted runtime supplies completion for the admitted request; this API
    cannot authenticate a provider or prove dispatch. Exact replay returns saved
    interpretation/disposition before current-state inspection. No claim state,
    counters or allowance change. All writes remain provisional until commit.
    """
    from expense_approval._semantic_execution_completion import _capture_completion

    return _capture_completion(
        connection,
        evaluation_id=evaluation_id,
        claim_id=claim_id,
        completed_at=completed_at,
        response_json=response_json,
        failure_code=failure_code,
    )


@dataclass(frozen=True, slots=True, repr=False)
class ExecutionProvenanceLookup:
    evaluation_id: str
    status: ExecutionProvenanceStatus
    admission: ExecutionAdmission | None = None
    capture: ExecutionCapture | None = None

    def __post_init__(self):
        _validate_identifier(self.evaluation_id)
        if type(self.status) is not ExecutionProvenanceStatus:
            raise TypeError("Lookup requires a controlled status.")
        needs_admission = self.status in (
            ExecutionProvenanceStatus.ADMITTED_ONLY,
            ExecutionProvenanceStatus.COMPLETED_UNATTESTED,
            ExecutionProvenanceStatus.CAPTURED,
        )
        if needs_admission != (self.admission is not None):
            raise ValueError("Lookup admission disagrees with status.")
        if (self.status is ExecutionProvenanceStatus.CAPTURED) != (
            self.capture is not None
        ):
            raise ValueError("Lookup capture disagrees with status.")
        for value, kind in (
            (self.admission, ExecutionAdmission),
            (self.capture, ExecutionCapture),
        ):
            if value is not None and (
                type(value) is not kind or value.evaluation_id != self.evaluation_id
            ):
                raise ValueError("Lookup record contradicts its identity.")


def read_execution_provenance(
    connection: sqlite3.Connection, *, evaluation_id: str
) -> ExecutionProvenanceLookup:
    """Corroborate historical records in a caller-owned consistent transaction.

    Never reassess current eligibility, select current J1 history or issue writes.
    All results rely on trusted persistence, not authentication of database origin.
    """
    from expense_approval._semantic_execution_provenance import _read_execution

    return _read_execution(connection, evaluation_id=evaluation_id)


def encode_execution_admission(value: ExecutionAdmission) -> str:
    from expense_approval._semantic_execution_codec import _encode_document

    return _encode_document(value, ExecutionAdmission, "jev-execution-admission")


def decode_execution_admission(text: str) -> ExecutionAdmission:
    from expense_approval._semantic_execution_codec import _decode_document

    return _decode_document(text, ExecutionAdmission, "jev-execution-admission")


def encode_execution_capture(value: ExecutionCapture) -> str:
    from expense_approval._semantic_execution_codec import _encode_document

    return _encode_document(value, ExecutionCapture, "jev-execution-capture")


def decode_execution_capture(text: str) -> ExecutionCapture:
    from expense_approval._semantic_execution_codec import _decode_document

    return _decode_document(text, ExecutionCapture, "jev-execution-capture")
