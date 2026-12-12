"""HTTP value contracts; no admission, routing or dispatch authority."""

from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    model_validator,
)

from expense_approval.claim_input import ReimbursementCategory
from expense_approval.claim_orchestration import ExecutionPlan, StageIdentifiers
from expense_approval.revision_admission import RevisionAction, _operation_id
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_prerequisites import PrerequisiteOutcome
from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier


def _identifier(value):
    _validate_identifier(value)
    return value


def _operation(value):
    _operation_id(value)
    return value


Identifier = Annotated[StrictStr, AfterValidator(_identifier)]
OperationId = Annotated[StrictStr, AfterValidator(_operation)]
DecimalText = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")]
ClaimStatus = Literal[
    "NEED_INFO", "HUMAN_REVIEW", "POLICY_RESTRICTION", "CANCELLED", "PROCESSABLE"
]


def decimal_text(value: Decimal | Fraction) -> str:
    """Exact finite decimal text, independent of ambient Decimal precision."""
    if isinstance(value, Fraction):
        denominator = value.denominator
        twos = fives = 0
        while denominator % 2 == 0:
            denominator //= 2
            twos += 1
        while denominator % 5 == 0:
            denominator //= 5
            fives += 1
        if denominator != 1:
            raise ValueError("Wire values require a finite decimal expansion.")
        places = max(twos, fives)
        coefficient = value.numerator * 2 ** (places - twos) * 5 ** (places - fives)
        parts = Decimal(coefficient).as_tuple()
        value = Decimal((parts.sign, parts.digits, -places))
    if not value.is_finite():
        raise ValueError("Wire decimals must be finite.")
    return format(value, "f")


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ErrorInfo(WireModel):
    code: str
    message: str


class ErrorResponse(WireModel):
    error: ErrorInfo


class AnchorView(WireModel):
    claim_id: Identifier
    revision_id: Identifier
    evidence_version: Annotated[int, Field(strict=True, gt=0)]
    status: ClaimStatus | None
    state_version: Annotated[int, Field(strict=True, gt=0)]

    def to_domain(self):
        return EvidenceAnchor(**self.model_dump())


class StageIdentifiersView(WireModel):
    evaluation_id: Identifier
    application_operation_id: OperationId
    allowance_restriction_operation_id: OperationId

    def to_domain(self):
        return StageIdentifiers(**self.model_dump())


class ExecutionPlanView(WireModel):
    evaluation_run_id: Identifier
    j1: StageIdentifiersView
    j2: StageIdentifiersView
    final_operation_id: OperationId

    def to_domain(self):
        return ExecutionPlan(
            self.evaluation_run_id,
            self.j1.to_domain(),
            self.j2.to_domain(),
            self.final_operation_id,
        )

    @model_validator(mode="after")
    def distinct_slots(self):
        self.to_domain()
        return self


class RetrySelectionView(WireModel):
    question_kind: Literal["J1", "J2"]
    failed_evaluation_id: Identifier


class CounterView(WireModel):
    used: int
    limit: int


class ClaimSummary(WireModel):
    anchor: AnchorView
    submitted_at: datetime
    original_submission_date: date
    reason_code: str | None
    message: str
    benefits_team_guidance: str | None
    invoice_date: date
    reimbursement_category: ReimbursementCategory
    invoice_item_amount: DecimalText
    requested_reimbursement: DecimalText


class ClaimPage(WireModel):
    items: list[ClaimSummary]
    limit: int
    offset: int
    next_offset: int | None


class ClaimEvidence(WireModel):
    employee_id: str | None
    merchant_name: str | None
    invoice_number: str | None
    invoice_line_number: int
    invoice_date: date
    invoice_item_name: str | None
    invoice_item_amount: DecimalText
    reimbursement_category: ReimbursementCategory
    requested_reimbursement: DecimalText
    employee_justification: str | None


class ObligationView(WireModel):
    context_id: str
    action: RevisionAction
    reason_code: str
    origin_event_id: str
    origin_anchor: AnchorView
    fields: dict[str, str]
    question_event_id: str | None
    question_revision: str | None
    question_text: str | None


class ContextView(WireModel):
    event_id: str | None
    mode: ContextMode | None
    reason_code: str | None
    obligation: ObligationView | None
    last_semantic_decision_event_id: str | None
    last_semantic_decision_attribution: (
        Literal["CURRENT", "HISTORICAL_STATE", "HISTORICAL_EVIDENCE"] | None
    )
    active_inability_operation_id: str | None


class RetryDescriptor(WireModel):
    target: AnchorView
    admission_operation_id: str | None
    question_kind: Literal["J1", "J2"]
    failed_evaluation_id: str
    applicability: PrerequisiteOutcome
    reason_code: str
    failure_kind: str | None
    failure_reason: str | None
    min_confidence: DecimalText
    min_probability_margin: DecimalText


class ActionView(WireModel):
    action: (
        RevisionAction
        | Literal["CANCELLATION", "COMPONENT_INABILITY", "TECHNICAL_RETRY"]
    )
    available: bool
    reason_code: str | None
    requires_candidate_validation: bool = False


class CurrentClaim(ClaimSummary):
    evidence: ClaimEvidence
    evidence_support: Literal["SUPPORTED", "UNSUPPORTED"]
    counters: dict[str, CounterView]
    context: ContextView
    actions: list[ActionView]
    technical_retry: RetryDescriptor | None


class AllowanceView(WireModel):
    category: ReimbursementCategory
    period_kind: Literal["ANNUAL", "MONTHLY"] | None
    year: int | None
    month: int | None
    cap: DecimalText | None
    consumed: DecimalText | None
    remaining: DecimalText | None


class AllowancesView(WireModel):
    employee_id: str
    invoice_date: date
    currency: Literal["INR"] = "INR"
    reservation: Literal[False] = False
    items: list[AllowanceView]
