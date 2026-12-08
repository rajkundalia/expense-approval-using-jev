"""Guarded local J2 application and historical receipts.

Constructed values establish consistency, not persistence origin, provider
authenticity, dispatch permission or current J2 admission authority.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from expense_approval._j2_clarification import CATALOG_REVISION, question_text
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.decision_policy import (
    PolicyAction,
    PolicyReason,
    PolicyRecommendation,
)
from expense_approval.evaluation_store import (
    _normalize_timestamp,
    _validate_failure_code,
    _validate_json_object,
)
from expense_approval.historical_j1 import J1HistoryOutcome, J1HistoryResolution
from expense_approval.j1_application import (
    ContextObservation,
    FinancialObservation,
    ObservationSupport,
)
from expense_approval.revision_admission import (
    RevisionCounters,
    RevisionState,
    _operation_id,
)
from expense_approval.revision_context import (
    ContextMode,
    RequestReason,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus
from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier
from expense_approval.semantic_responses import (
    ResponseInterpretationError,
    _settings_threshold,
)
from expense_approval.settings import Settings


class J2ApplicationConflict(ValueError):
    """An operation ID belongs to a different normalized command/event."""


class MalformedJ2ApplicationHistory(ValueError):
    """Recognized required application facts contradict their contracts."""


class UnsupportedJ2ApplicationHistory(ValueError):
    """Required application history cannot be interpreted by this revision."""


class ApplicationOutcome(StrEnum):
    APPLIED = "APPLIED"
    HANDOFF = "HANDOFF"
    STALE = "STALE"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"
    ALREADY_RECORDED = "ALREADY_RECORDED"


class AssessmentOutcome(StrEnum):
    READY = "READY"
    BLOCKED = "BLOCKED"


class ApplicationBlocker(StrEnum):
    SOURCE_UNPROVEN = "SOURCE_UNPROVEN"
    SOURCE_UNSUPPORTED = "SOURCE_UNSUPPORTED"
    SOURCE_PENDING = "SOURCE_PENDING"
    COMPLETED_UNATTESTED = "COMPLETED_UNATTESTED"
    STALE_CAPTURE = "STALE_CAPTURE"
    CURRENT_EVIDENCE_UNSUPPORTED = "CURRENT_EVIDENCE_UNSUPPORTED"
    CONTEXT_UNPROVEN = "CONTEXT_UNPROVEN"
    CONTEXT_UNSUPPORTED = "CONTEXT_UNSUPPORTED"
    IDENTITY_BLOCKED = "IDENTITY_BLOCKED"
    THRESHOLDS_CHANGED = "THRESHOLDS_CHANGED"
    FINANCIAL_EVIDENCE_UNSUPPORTED = "FINANCIAL_EVIDENCE_UNSUPPORTED"
    EMPLOYEE_RESPONSE_REQUIRED = "EMPLOYEE_RESPONSE_REQUIRED"
    J1_PREREQUISITE_UNSUPPORTED = "J1_PREREQUISITE_UNSUPPORTED"
    J1_SELECTION_CHANGED = "J1_SELECTION_CHANGED"
    J1_PREREQUISITE_NOT_SATISFIED = "J1_PREREQUISITE_NOT_SATISFIED"
    NO_APPLICATION_AUTHORITY = "NO_APPLICATION_AUTHORITY"


def _exact(value: object, kind: type) -> None:
    if type(value) is not kind:
        raise TypeError("Application value requires its exact declared type.")


def _instant(value: datetime) -> datetime:
    _exact(value, datetime)
    return datetime.fromisoformat(_normalize_timestamp(value, "Application instant"))


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationCommand:
    operation_id: str
    evaluation_id: str
    target: EvidenceAnchor
    min_confidence: Fraction
    min_probability_margin: Fraction
    occurred_at: datetime

    def __post_init__(self) -> None:
        _operation_id(self.operation_id)
        _validate_identifier(self.evaluation_id)
        _exact(self.target, EvidenceAnchor)
        for name in ("min_confidence", "min_probability_margin"):
            value = getattr(self, name)
            _exact(value, Fraction)
            if not 0 <= value <= 1 or _settings_threshold(float(value), name) != value:
                raise ValueError(
                    "Application threshold must retain effective Settings."
                )
        object.__setattr__(self, "occurred_at", _instant(self.occurred_at))

    @classmethod
    def from_settings(
        cls, *, operation_id, evaluation_id, target, settings, occurred_at
    ):
        _exact(settings, Settings)
        return cls(
            operation_id,
            evaluation_id,
            target,
            _settings_threshold(settings.jev_min_confidence, "jev_min_confidence"),
            _settings_threshold(
                settings.jev_min_probability_margin, "jev_min_probability_margin"
            ),
            occurred_at,
        )


@dataclass(frozen=True, slots=True, repr=False)
class J2CandidateObservation:
    evaluation_id: str
    target: EvidenceAnchor
    evaluation_run_id: str
    question_revision: str
    model_version: str
    input_snapshot_json: str
    started_at: datetime
    completed_at: datetime | None
    write_disposition: str | None
    admission_present: bool
    capture_present: bool

    def __post_init__(self) -> None:
        _exact(self.target, EvidenceAnchor)
        for value in (
            self.evaluation_id,
            self.evaluation_run_id,
            self.question_revision,
            self.model_version,
        ):
            _validate_identifier(value)
        _exact(self.input_snapshot_json, str)
        _validate_json_object(self.input_snapshot_json, "Observed candidate request")
        object.__setattr__(self, "started_at", _instant(self.started_at))
        if self.completed_at is not None:
            object.__setattr__(self, "completed_at", _instant(self.completed_at))
            if self.completed_at < self.started_at:
                raise ValueError("Candidate completion precedes admission/start.")
        if self.write_disposition not in (None, "APPLIED", "STALE", "DIAGNOSTIC") or (
            self.completed_at is None and self.write_disposition is not None
        ):
            raise ValueError("Invalid observed completion disposition.")
        _exact(self.admission_present, bool)
        _exact(self.capture_present, bool)
        if self.capture_present and (
            not self.admission_present or self.completed_at is None
        ):
            raise ValueError("Capture requires admission and completion.")


def _rank(
    candidates: Sequence[J2CandidateObservation],
) -> tuple[J2CandidateObservation, ...]:
    ordered = sorted(candidates, key=lambda item: item.evaluation_id)
    ordered.sort(key=lambda item: item.started_at, reverse=True)
    return tuple(ordered)


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationSelection:
    target: EvidenceAnchor
    candidates: tuple[J2CandidateObservation, ...]
    selected_evaluation_id: str

    def __post_init__(self) -> None:
        _exact(self.target, EvidenceAnchor)
        _exact(self.candidates, tuple)
        for candidate in self.candidates:
            _exact(candidate, J2CandidateObservation)
            if candidate.target != self.target:
                raise ValueError(
                    "Application selection requires exact-anchor candidates."
                )
        if not self.candidates or len(
            {c.evaluation_id for c in self.candidates}
        ) != len(self.candidates):
            raise ValueError("Selection requires unique, nonempty candidates.")
        if (
            self.candidates != _rank(self.candidates)
            or self.selected_evaluation_id != self.candidates[0].evaluation_id
        ):
            raise ValueError("Selection contradicts deterministic application ranking.")


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationAssessment:
    target: EvidenceAnchor
    outcome: AssessmentOutcome
    blocker: ApplicationBlocker | None
    source_status: ExecutionProvenanceStatus
    financial: FinancialObservation
    evidence_admission_event_id: str | None = None
    blocking_claim_id: str | None = None
    saved_j1_evaluation_id: str | None = None
    current_j1: J1HistoryResolution | None = None

    def __post_init__(self) -> None:
        _exact(self.target, EvidenceAnchor)
        _exact(self.outcome, AssessmentOutcome)
        _exact(self.source_status, ExecutionProvenanceStatus)
        _exact(self.financial, FinancialObservation)
        for identifier in (
            self.evidence_admission_event_id,
            self.blocking_claim_id,
            self.saved_j1_evaluation_id,
        ):
            if identifier is not None:
                _validate_identifier(identifier)
        if self.current_j1 is not None:
            _exact(self.current_j1, J1HistoryResolution)
            if self.current_j1.target_anchor != self.target:
                raise ValueError("Current J1 observation has another target.")
        if self.outcome is AssessmentOutcome.READY:
            if (
                self.blocker is not None
                or self.source_status is not ExecutionProvenanceStatus.CAPTURED
                or self.evidence_admission_event_id is None
                or self.saved_j1_evaluation_id is None
                or self.financial.support is not ObservationSupport.SUPPORTED
            ):
                raise ValueError(
                    "Ready application requires supported source, admission, J1 and finances."
                )
        else:
            _exact(self.blocker, ApplicationBlocker)
            financial_support = (
                ObservationSupport.UNSUPPORTED
                if self.blocker is ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
                else ObservationSupport.NOT_ASSESSED
            )
            if self.financial.support is not financial_support:
                raise ValueError(
                    "Blocked financial observation contradicts reached stage."
                )
        if (self.blocking_claim_id is not None) != (
            self.blocker is ApplicationBlocker.IDENTITY_BLOCKED
        ) or self.blocking_claim_id == self.target.claim_id:
            raise ValueError("Identity blocker requires another owner.")
        expected = {
            ApplicationBlocker.SOURCE_UNPROVEN: ExecutionProvenanceStatus.ABSENT,
            ApplicationBlocker.SOURCE_PENDING: ExecutionProvenanceStatus.ADMITTED_ONLY,
            ApplicationBlocker.SOURCE_UNSUPPORTED: ExecutionProvenanceStatus.UNSUPPORTED,
            ApplicationBlocker.COMPLETED_UNATTESTED: ExecutionProvenanceStatus.COMPLETED_UNATTESTED,
            ApplicationBlocker.STALE_CAPTURE: ExecutionProvenanceStatus.CAPTURED,
        }.get(self.blocker)
        if expected is not None and self.source_status is not expected:
            raise ValueError("Source blocker contradicts provenance.")
        j1_blockers = {
            ApplicationBlocker.J1_PREREQUISITE_UNSUPPORTED,
            ApplicationBlocker.J1_SELECTION_CHANGED,
            ApplicationBlocker.J1_PREREQUISITE_NOT_SATISFIED,
        }
        if self.blocker in j1_blockers and self.current_j1 is None:
            raise ValueError("J1 blocker requires its complete resolution.")
        if self.current_j1 is not None:
            resolution = self.current_j1
            if self.blocker is ApplicationBlocker.J1_PREREQUISITE_UNSUPPORTED:
                valid = resolution.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE
            elif self.blocker is ApplicationBlocker.J1_SELECTION_CHANGED:
                valid = (
                    resolution.outcome is not J1HistoryOutcome.UNSUPPORTED_EVIDENCE
                    and resolution.selected_evaluation_id != self.saved_j1_evaluation_id
                )
            elif self.blocker is ApplicationBlocker.J1_PREREQUISITE_NOT_SATISFIED:
                valid = (
                    resolution.selected_evaluation_id == self.saved_j1_evaluation_id
                    and not resolution.satisfies_j2_prerequisite
                )
            else:
                valid = (
                    self.blocker
                    in (None, ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED)
                    and resolution.selected_evaluation_id == self.saved_j1_evaluation_id
                    and resolution.satisfies_j2_prerequisite
                )
            if not valid:
                raise ValueError("J1 observation contradicts the assessment stage.")


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationFailure:
    kind: str
    reason: str

    def __post_init__(self) -> None:
        _exact(self.kind, str)
        _exact(self.reason, str)
        if self.kind == "RECORDED_FAILURE":
            _validate_failure_code(self.reason)
        else:
            ResponseInterpretationError(kind=self.kind, reason=self.reason)


@dataclass(frozen=True, slots=True, repr=False)
class J2SemanticQuestion:
    event_id: str
    catalog_revision: str
    category: ReimbursementCategory
    text: str
    anchor: EvidenceAnchor

    def __post_init__(self) -> None:
        _validate_identifier(self.event_id)
        _exact(self.anchor, EvidenceAnchor)
        _exact(self.category, ReimbursementCategory)
        _exact(self.catalog_revision, str)
        _exact(self.text, str)
        if self.catalog_revision != CATALOG_REVISION or self.text != question_text(
            self.category
        ):
            raise ValueError("Question must match the exact supported catalog.")


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationRecord:
    command: J2ApplicationCommand
    outcome: ApplicationOutcome
    reason: str
    before: RevisionState
    after: RevisionState
    context_before: ContextObservation
    context_after: ContextObservation
    selection: J2ApplicationSelection | None = None
    assessment: J2ApplicationAssessment | None = None
    recommendation: PolicyRecommendation | None = None
    failure: J2ApplicationFailure | None = None
    issued_context_event_id: str | None = None
    retired_context_event_id: str | None = None
    prior_semantic_decision_event_id: str | None = None
    terminal_decision_event_id: str | None = None
    recorded_handoff_anchor: EvidenceAnchor | None = None
    canonical_operation_id: str | None = None
    issued_question: J2SemanticQuestion | None = None

    def __post_init__(self) -> None:
        _exact(self.command, J2ApplicationCommand)
        _exact(self.outcome, ApplicationOutcome)
        _exact(self.reason, str)
        for state in (self.before, self.after):
            _exact(state, RevisionState)
            if state.anchor.claim_id != self.command.target.claim_id:
                raise ValueError("Application state has another owner.")
        for observation, state in (
            (self.context_before, self.before),
            (self.context_after, self.after),
        ):
            _exact(observation, ContextObservation)
            if observation.context is not None and observation.context.state != state:
                raise ValueError("Observed context contradicts recorded state.")
        for value in (
            self.issued_context_event_id,
            self.retired_context_event_id,
            self.prior_semantic_decision_event_id,
            self.terminal_decision_event_id,
        ):
            if value is not None:
                _validate_identifier(value)
        if self.canonical_operation_id is not None:
            _operation_id(self.canonical_operation_id)
            if self.canonical_operation_id == self.command.operation_id:
                raise ValueError("Application cannot canonically reference itself.")
        if self.selection is not None:
            _exact(self.selection, J2ApplicationSelection)
            if (
                self.selection.target != self.command.target
                or self.command.evaluation_id
                not in {c.evaluation_id for c in self.selection.candidates}
            ):
                raise ValueError("Selection must include the requested source.")
            if any(
                c.started_at > self.command.occurred_at
                or (
                    c.completed_at is not None
                    and c.completed_at > self.command.occurred_at
                )
                for c in self.selection.candidates
            ):
                raise ValueError("Application predates its observed candidates.")
        if self.assessment is not None:
            _exact(self.assessment, J2ApplicationAssessment)
            if self.assessment.target != self.command.target:
                raise ValueError("Assessment has another target.")
            resolution = self.assessment.current_j1
            if resolution is not None and (
                resolution.min_confidence,
                resolution.min_probability_margin,
            ) != (self.command.min_confidence, self.command.min_probability_margin):
                raise ValueError(
                    "Current J1 thresholds must match the application command."
                )
        accepted = self.outcome in (
            ApplicationOutcome.APPLIED,
            ApplicationOutcome.HANDOFF,
        )
        if (
            self.before.anchor.evidence_version < self.command.target.evidence_version
            or self.before.anchor.state_version < self.command.target.state_version
        ):
            raise ValueError(
                "Observed current coordinates cannot precede the evaluated source."
            )
        if accepted or self.outcome is ApplicationOutcome.BLOCKED:
            if (
                self.before.anchor != self.command.target
                or self.selection is None
                or self.selection.selected_evaluation_id != self.command.evaluation_id
                or self.assessment is None
            ):
                raise ValueError(
                    "Selected application requires current source and assessment."
                )
            if (self.assessment.outcome is AssessmentOutcome.READY) != accepted:
                raise ValueError("Application outcome contradicts assessment.")
            selected = self.selection.candidates[0]
            status = self.assessment.source_status
            if status is ExecutionProvenanceStatus.CAPTURED and (
                not selected.admission_present
                or not selected.capture_present
                or selected.completed_at is None
            ):
                raise ValueError(
                    "Captured source requires an observed admission and completion pair."
                )
            if status is ExecutionProvenanceStatus.ADMITTED_ONLY and (
                not selected.admission_present
                or selected.capture_present
                or selected.completed_at is not None
            ):
                raise ValueError("Pending source contradicts its observed candidate.")
            if status is ExecutionProvenanceStatus.ABSENT and (
                selected.admission_present or selected.capture_present
            ):
                raise ValueError(
                    "Legacy source cannot claim observed execution provenance."
                )
            if status is ExecutionProvenanceStatus.COMPLETED_UNATTESTED and (
                not selected.admission_present
                or selected.capture_present
                or selected.completed_at is None
            ):
                raise ValueError(
                    "Unattested source contradicts its observed candidate."
                )
            if accepted and selected.write_disposition is not None:
                raise ValueError(
                    "Accepted application requires non-stale guarded capture."
                )
        if not accepted:
            if self.issued_question is not None:
                raise ValueError("Audit-only outcomes cannot issue a question.")
            self._audit_invariants()
            return
        if (
            self.canonical_operation_id is not None
            or self.context_before.support
            not in (ObservationSupport.SUPPORTED, ObservationSupport.ABSENT)
        ):
            raise ValueError(
                "Accepted application needs proven before-context availability."
            )
        before_context = self.context_before.context
        if before_context is None and self.before.anchor.status is not None:
            raise ValueError("Only initial application can have no before-context.")
        if self.before.anchor.status is None and (
            self.before.anchor.evidence_version != 1
            or self.before.anchor.state_version != 1
            or self.before.reason_code is not None
            or self.before.counters != RevisionCounters(0, 0, 0, 0)
            or self.before.question_event_id is not None
            or before_context is not None
        ):
            raise ValueError(
                "Initial application requires its original pre-context state."
            )
        prior = (
            before_context.last_semantic_decision_event_id if before_context else None
        )
        if self.prior_semantic_decision_event_id != prior:
            raise ValueError("Prior semantic decision must be preserved exactly.")
        if (
            before_context is not None
            and before_context.mode is not ContextMode.AWAITING_EVALUATION
            and not (
                before_context.mode is ContextMode.NO_EMPLOYEE_ACTION
                and self.before.anchor.status == "HUMAN_REVIEW"
                and self.before.reason_code == "TECHNICAL_FAILURE"
            )
        ):
            raise ValueError(
                "Application requires initial, awaiting or technical-retry authority."
            )
        if self.recommendation is not None:
            _exact(self.recommendation, PolicyRecommendation)
            if self.recommendation.reason not in {
                PolicyReason.J2_SUPPORTED,
                PolicyReason.J2_UNRELATED,
                PolicyReason.J2_INCONSISTENT,
                PolicyReason.J2_UNCLEAR,
                PolicyReason.J2_UNRELIABLE,
                PolicyReason.J2_SEMANTIC_LIMIT_REACHED,
            }:
                raise ValueError("J2 application cannot apply another question policy.")
            if (
                self.recommendation.reason is PolicyReason.J2_SEMANTIC_LIMIT_REACHED
                and self.before.counters.semantic_responses != 2
            ):
                raise ValueError(
                    "Semantic exhaustion requires exactly two accepted responses."
                )
        if self.failure is not None:
            _exact(self.failure, J2ApplicationFailure)
        if (self.recommendation is None) == (self.failure is None):
            raise ValueError(
                "Accepted application requires exactly one classification."
            )
        if self.before.anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
            raise ValueError("Application cannot mutate terminal source state.")
        if self.recorded_handoff_anchor is not None:
            _exact(self.recorded_handoff_anchor, EvidenceAnchor)
        if (self.recorded_handoff_anchor is not None) != (
            self.outcome is ApplicationOutcome.HANDOFF
        ):
            raise ValueError("Only a handoff retains a recorded continuation anchor.")
        if self.outcome is ApplicationOutcome.HANDOFF:
            if (
                self.recommendation is None
                or self.recommendation.action
                is not PolicyAction.CONTINUE_TO_FINAL_CHECKS
                or self.reason != PolicyReason.J2_SUPPORTED.value
                or self.recorded_handoff_anchor != self.after.anchor
            ):
                raise ValueError("Handoff requires a matching J2 recommendation.")
            if self.before == self.after:
                if (
                    self.context_before != self.context_after
                    or self.issued_context_event_id is not None
                    or (
                        before_context is None and self.before.anchor.status is not None
                    )
                    or (
                        before_context is not None
                        and before_context.mode is not ContextMode.AWAITING_EVALUATION
                    )
                ):
                    raise ValueError(
                        "Unchanged handoff requires initial or awaiting state."
                    )
            else:
                if (
                    before_context is None
                    or before_context.mode is not ContextMode.NO_EMPLOYEE_ACTION
                    or self.before.reason_code != "TECHNICAL_FAILURE"
                    or self.before.anchor.status != "HUMAN_REVIEW"
                    or self.after.anchor.status != "HUMAN_REVIEW"
                    or self.after.reason_code != "REVISION_ADMITTED_PENDING_EVALUATION"
                ):
                    raise ValueError(
                        "Recovery handoff requires exact technical review."
                    )
        elif self.recorded_handoff_anchor is not None or (
            self.recommendation is not None
            and self.recommendation.action is PolicyAction.CONTINUE_TO_FINAL_CHECKS
        ):
            raise ValueError("Applied outcomes cannot issue a handoff.")
        terminal = (
            self.recommendation is not None
            and self.recommendation.reason is PolicyReason.J2_UNRELATED
        )
        if self.before != self.after:
            a, b = self.before.anchor, self.after.anchor
            if (a.claim_id, a.revision_id, a.evidence_version, a.state_version + 1) != (
                b.claim_id,
                b.revision_id,
                b.evidence_version,
                b.state_version,
            ) or self.before.counters != self.after.counters:
                raise ValueError(
                    "Application may advance only state, never evidence or counters."
                )
            if terminal:
                if (
                    self.after.anchor.status != "POLICY_RESTRICTION"
                    or self.after.reason_code != "J2_UNRELATED"
                    or self.context_after.support is not ObservationSupport.ABSENT
                    or self.issued_context_event_id is not None
                    or self.terminal_decision_event_id != self.command.operation_id
                    or self.retired_context_event_id != self.context_before.event_id
                ):
                    raise ValueError(
                        "Semantic restriction requires receipt-based retirement."
                    )
            else:
                self._issued_context_invariants()
        elif self.outcome is not ApplicationOutcome.HANDOFF:
            raise ValueError("Applied lifecycle outcomes must advance state.")
        if (
            not (
                self.recommendation is not None
                and self.recommendation.action
                is PolicyAction.REQUEST_PURPOSE_CLARIFICATION
            )
            and self.after.question_event_id is not None
        ):
            raise ValueError("Only clarification has an active question pointer.")
        if not terminal and (
            self.retired_context_event_id is not None
            or self.terminal_decision_event_id is not None
        ):
            raise ValueError(
                "Only semantic restriction retires terminal context authority."
            )
        if self.failure is None:
            resolution = self.assessment.current_j1
            if (
                resolution is None
                or not resolution.satisfies_j2_prerequisite
                or resolution.selected_evaluation_id
                != self.assessment.saved_j1_evaluation_id
                or (resolution.min_confidence, resolution.min_probability_margin)
                != (self.command.min_confidence, self.command.min_probability_margin)
            ):
                raise ValueError(
                    "Semantic application requires the original currently eligible J1."
                )
        elif self.assessment.current_j1 is not None:
            raise ValueError(
                "Technical referral cannot claim renewed semantic J1 authority."
            )
        clarification = (
            self.recommendation is not None
            and self.recommendation.action is PolicyAction.REQUEST_PURPOSE_CLARIFICATION
        )
        if clarification != (self.issued_question is not None):
            raise ValueError("Only clarification issues a question.")
        if self.issued_question is not None:
            _exact(self.issued_question, J2SemanticQuestion)
            obligation = self.context_after.context.obligation
            question = self.issued_question
            if (
                self.before.counters.semantic_responses >= 2
                or question.anchor != self.after.anchor
                or self.after.question_event_id != question.event_id
                or (
                    obligation.question_event_id,
                    obligation.question_revision,
                    obligation.question_text,
                )
                != (question.event_id, question.catalog_revision, question.text)
                or dict(obligation.fields)["reimbursement_category"]
                != question.category.value
            ):
                raise ValueError(
                    "Issued question contradicts obligation, category or response limit."
                )
            if (
                len(
                    {
                        self.command.operation_id,
                        self.issued_context_event_id,
                        question.event_id,
                        obligation.context_id,
                    }
                )
                != 4
            ):
                raise ValueError("Issued artifacts need distinct identities.")
        if self.failure is not None:
            if (
                self.reason != "TECHNICAL_FAILURE"
                or self.after.anchor.status != "HUMAN_REVIEW"
                or self.after.reason_code != "TECHNICAL_FAILURE"
            ):
                raise ValueError("Failure application requires technical review.")
        elif self.reason != self.recommendation.reason.value:
            raise ValueError("Application reason contradicts recommendation.")

    def _issued_context_invariants(self) -> None:
        observation = self.context_after
        context = observation.context
        if (
            observation.support is not ObservationSupport.SUPPORTED
            or self.issued_context_event_id != observation.event_id
            or self.issued_context_event_id
            in (None, self.command.operation_id, self.context_before.event_id)
        ):
            raise ValueError(
                "Lifecycle application must identify its new context event."
            )
        if (
            context.previous_context_event_id != self.context_before.event_id
            or context.consumption is not None
        ):
            raise ValueError(
                "Issued context must preserve predecessor and invent no consumption."
            )
        if context.last_semantic_decision_event_id != (
            self.prior_semantic_decision_event_id
            if self.failure
            else self.issued_context_event_id
        ):
            raise ValueError("Issued semantic-decision reference is inconsistent.")
        if self.outcome is ApplicationOutcome.HANDOFF:
            if context.mode is not ContextMode.AWAITING_EVALUATION:
                raise ValueError("Recovery handoff requires awaiting context.")
        elif (
            self.failure is not None
            or self.recommendation.action is PolicyAction.REFER_TO_BENEFITS
        ):
            expected = "TECHNICAL_FAILURE" if self.failure else self.reason
            if (
                context.mode is not ContextMode.NO_EMPLOYEE_ACTION
                or self.after.anchor.status != "HUMAN_REVIEW"
                or self.after.reason_code != expected
            ):
                raise ValueError("Referral requires exact no-action review context.")
        elif self.recommendation.action is PolicyAction.REQUEST_PURPOSE_CLARIFICATION:
            reason = RequestReason.SEMANTIC_CLARIFICATION
            obligation = context.obligation
            if (
                self.after.anchor.status != "NEED_INFO"
                or self.after.reason_code != reason.value
                or context.mode is not ContextMode.OPEN_EMPLOYEE_ACTION
                or obligation.reason_code is not reason
                or obligation.origin_event_id != self.issued_context_event_id
                or obligation.origin_anchor != self.after.anchor
            ):
                raise ValueError(
                    "Correction requires its exact originating obligation."
                )
        else:
            raise ValueError("Application recommendation is outside J2 scope.")

    def _audit_invariants(self) -> None:
        if (
            self.before != self.after
            or self.context_before != self.context_after
            or any(
                value is not None
                for value in (
                    self.recommendation,
                    self.failure,
                    self.issued_context_event_id,
                    self.retired_context_event_id,
                    self.prior_semantic_decision_event_id,
                    self.terminal_decision_event_id,
                    self.recorded_handoff_anchor,
                )
            )
        ):
            raise ValueError(
                "Audit-only outcomes cannot claim lifecycle/classification effects."
            )
        if self.outcome is ApplicationOutcome.BLOCKED:
            if self.reason != self.assessment.blocker.value:
                raise ValueError("Blocked reason must retain the application blocker.")
        elif self.assessment is not None:
            raise ValueError("Unreached assessment must be absent.")
        if self.outcome is ApplicationOutcome.SUPERSEDED:
            if (
                self.reason != "ANOTHER_CANDIDATE_SELECTED"
                or self.before.anchor != self.command.target
                or self.selection is None
                or self.selection.selected_evaluation_id == self.command.evaluation_id
            ):
                raise ValueError(
                    "Supersession requires a different selected candidate."
                )
        elif (
            self.outcome is not ApplicationOutcome.BLOCKED
            and self.selection is not None
        ):
            raise ValueError("Unreached selection must be absent.")
        if self.outcome is ApplicationOutcome.STALE and (
            self.reason != "CURRENT_ANCHOR_CHANGED"
            or self.before.anchor == self.command.target
        ):
            raise ValueError("Stale observation requires changed coordinates.")
        if self.outcome is ApplicationOutcome.ALREADY_RECORDED:
            if (
                self.reason != "EVALUATION_ALREADY_HANDLED"
                or self.canonical_operation_id is None
            ):
                raise ValueError(
                    "Duplicate observation requires its canonical operation."
                )
        elif self.canonical_operation_id is not None:
            raise ValueError(
                "Only duplicate application references a canonical operation."
            )

    @property
    def issued_obligation(self):
        return (
            self.context_after.context.obligation
            if self.issued_context_event_id
            else None
        )


@dataclass(frozen=True, slots=True, repr=False)
class J2ApplicationResult:
    record: J2ApplicationRecord
    replayed: bool
    next_step_anchor: EvidenceAnchor | None

    def __post_init__(self) -> None:
        _exact(self.record, J2ApplicationRecord)
        _exact(self.replayed, bool)
        if self.next_step_anchor is not None:
            _exact(self.next_step_anchor, EvidenceAnchor)
        expected = (
            self.record.recorded_handoff_anchor
            if not self.replayed and self.record.outcome is ApplicationOutcome.HANDOFF
            else None
        )
        if self.next_step_anchor != expected:
            raise ValueError(
                "Only newly recorded handoff returns a next-step observation."
            )


def read_j2_application(
    connection: sqlite3.Connection, *, operation_id: str
) -> J2ApplicationRecord:
    """Corroborate historical application records; grants no present authority."""
    from expense_approval._j2_application_history import _read_application

    return _read_application(connection, operation_id=operation_id)


def apply_j2_outcome(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    evaluation_id: str,
    target: EvidenceAnchor,
    settings: Settings,
    occurred_at: datetime,
) -> J2ApplicationResult:
    """Apply supported captured J2 in a caller-owned short BEGIN IMMEDIATE.

    Results are provisional until outer commit. Technical failures refer to
    review; technical-only contexts require independently admitted named retries.
    A handoff records historical semantic support, never final-processing authority.
    """
    from expense_approval._j2_application_store import _apply

    command = J2ApplicationCommand.from_settings(
        operation_id=operation_id,
        evaluation_id=evaluation_id,
        target=target,
        settings=settings,
        occurred_at=occurred_at,
    )
    return _apply(connection, command)


def encode_j2_application(record: J2ApplicationRecord) -> str:
    from expense_approval._j2_application_codec import _encode_receipt

    return _encode_receipt(record)


def decode_j2_application(text: str) -> J2ApplicationRecord:
    from expense_approval._j2_application_codec import _decode_receipt

    return _decode_receipt(text)
