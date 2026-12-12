"""Read-only history wire values; support and current authority stay explicit."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import Field

from expense_approval.api_models import (
    AnchorView,
    DecimalText,
    FieldIssueView,
    WireModel,
)

Support = Literal["SUPPORTED", "UNSUPPORTED"]
Attribution = Literal["CURRENT", "HISTORICAL_STATE", "HISTORICAL_EVIDENCE"]


class RevisionHistoryView(WireModel):
    revision_id: str
    evidence_version: int | None
    submitted_at: datetime
    action: str
    disposition: str
    capture_support: Literal["SUPPORTED", "PARTIAL", "UNSUPPORTED"]
    capture: dict[str, Any] | None
    invoice_date: date | None
    reimbursement_category: str | None
    invoice_item_amount: DecimalText | None
    requested_reimbursement: DecimalText | None
    operation_id: str | None = None
    validation_issues: list[FieldIssueView] = Field(default_factory=list)


class EventHistoryView(WireModel):
    event_id: str
    kind: str
    occurred_at: datetime
    revision_id: str | None
    evidence_version: int | None
    evaluation_id: str | None
    from_status: str | None
    to_status: str | None
    support: Support
    operation_id: str | None = None


class J1ReuseView(WireModel):
    target: AnchorView
    source: AnchorView | None
    selected_evaluation_id: str | None
    outcome: str
    reason_code: str
    historically_applicable: bool
    reuse_eligible: bool
    satisfies_j2_prerequisite: bool
    evidence_interval: list[dict[str, str | int]]
    min_confidence: DecimalText
    min_probability_margin: DecimalText


class OperationHistoryView(WireModel):
    operation_id: str
    kind: str
    occurred_at: datetime
    support: Support
    outcome: str | None = None
    reason_code: str | None = None
    message: str | None = None
    benefits_team_guidance: str | None = None
    target: AnchorView | None = None
    before: AnchorView | None = None
    after: AnchorView | None = None
    attribution: Attribution | None = None
    produces_state: bool = False
    is_decision: bool = False
    evaluation_id: str | None = None
    j2_evaluation_id: str | None = None
    selected_j1_evaluation_id: str | None = None
    handoff_operation_id: str | None = None
    context_event_ids: list[str] = Field(default_factory=list)
    j1_reuse: J1ReuseView | None = None
    attempted_revision_id: str | None = None
    validation_issues: list[FieldIssueView] = Field(default_factory=list)


class ChoiceHistoryView(WireModel):
    model_version: str
    interpreter_revision: str
    chosen_label: str
    confidence: DecimalText
    probabilities: dict[str, DecimalText]
    min_confidence: DecimalText
    min_probability_margin: DecimalText
    margin: DecimalText
    confidence_passes: bool
    margin_passes: bool
    reliable: bool


class FailureHistoryView(WireModel):
    kind: str
    reason_code: str


class EvaluationHistoryView(WireModel):
    evaluation_id: str
    evaluation_run_id: str
    question_kind: str
    model_version: str
    question_revision: str
    started_at: datetime
    completed_at: datetime | None
    stored_disposition: str | None
    stored_evidence_version: int
    stored_expected_status: str | None
    stored_expected_state_version: int
    support: Support
    provenance_status: str
    completion: str
    input_anchor: AnchorView | None = None
    observed_capture_anchor: AnchorView | None = None
    attribution: Attribution | None = None
    admission_event_id: str | None = None
    retry_evaluation_id: str | None = None
    retry_witness: dict[str, Any] | None = None
    selected_j1_evaluation_id: str | None = None
    j1_reuse: J1ReuseView | None = None
    interpreter_revision: str | None = None
    min_confidence: DecimalText | None = None
    min_probability_margin: DecimalText | None = None
    choice: ChoiceHistoryView | None = None
    failure: FailureHistoryView | None = None
    application_operation_ids: list[str] = Field(default_factory=list)
    application_completion: Literal["ABSENT", "RECORDED"] = "ABSENT"
    finalization_operation_ids: list[str] = Field(default_factory=list)
    finalization_completion: Literal["ABSENT", "RECORDED", "NOT_APPLICABLE"] = (
        "NOT_APPLICABLE"
    )


class DiagnosticHistoryView(WireModel):
    evaluation_id: str | None
    question_kind: Literal["J3", "J4"]
    support: Support
    completion: Literal["ABSENT", "INCOMPLETE", "FINDING", "FAILURE", "UNSUPPORTED"]
    display_status: str
    model_version: str | None = None
    question_revision: str | None = None
    interpreter_revision: str | None = None
    subject_event_id: str | None = None
    anchor: AnchorView | None = None
    attribution: Attribution | None = None
    provenance: dict[str, Any] | None = None
    evidence: dict[str, str] | None = None
    earlier_evidence: dict[str, str] | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    stored_disposition: str | None = None
    probability: DecimalText | None = None
    score: DecimalText | None = None
    confidence: DecimalText | None = None
    probabilities: dict[str, DecimalText] | None = None
    legend: dict[str, Any] | None = None
    failure: FailureHistoryView | None = None
    disclaimer: str | None = None


class ClaimHistoryView(WireModel):
    claim_id: str
    current_anchor: AnchorView
    revisions: list[RevisionHistoryView]
    events: list[EventHistoryView]
    operations: list[OperationHistoryView]
    evaluations: list[EvaluationHistoryView]
    diagnostics: list[DiagnosticHistoryView]


class DecisionDetailsView(WireModel):
    claim_id: str
    current_anchor: AnchorView
    current_reason_code: str | None
    message: str
    benefits_team_guidance: str | None
    current_state_support: Support
    current_state_event_id: str | None
    current_state_producer: OperationHistoryView | None
    current_decision: OperationHistoryView | None
    retained_semantic_reference: OperationHistoryView | None
    operations: list[OperationHistoryView]
    evaluations: list[EvaluationHistoryView]
    diagnostics: list[DiagnosticHistoryView]
