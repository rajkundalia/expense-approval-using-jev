"""Guarded local J1 application and historical receipts.

Constructed values establish consistency, not persistence origin, provider
authenticity, dispatch permission or current J2 admission authority.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from expense_approval.allowance_policy import AllowanceAssessment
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
from expense_approval.initial_admission import _validate_allowance_value
from expense_approval.revision_admission import (
    PENDING_EVALUATION_REASON,
    RevisionCounters,
    RevisionState,
    _operation_id,
)
from expense_approval.revision_context import (
    ContextMode,
    RequestReason,
    RevisionContext,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus
from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier
from expense_approval.semantic_responses import (
    ResponseInterpretationError,
    _settings_threshold,
)
from expense_approval.settings import Settings


class J1ApplicationConflict(ValueError):
    """An operation ID belongs to a different normalized command/event."""


class MalformedJ1ApplicationHistory(ValueError):
    """Recognized required application facts contradict their contracts."""


class UnsupportedJ1ApplicationHistory(ValueError):
    """Required application history cannot be interpreted by this revision."""


class ApplicationOutcome(StrEnum):
    APPLIED = "APPLIED"
    HANDOFF = "HANDOFF"
    STALE = "STALE"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"
    ALREADY_RECORDED = "ALREADY_RECORDED"


class ObservationSupport(StrEnum):
    NOT_ASSESSED = "NOT_ASSESSED"
    UNSUPPORTED = "UNSUPPORTED"
    SUPPORTED = "SUPPORTED"
    ABSENT = "ABSENT"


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
    NO_APPLICATION_AUTHORITY = "NO_APPLICATION_AUTHORITY"


def _exact(value, kind):
    if type(value) is not kind:
        raise TypeError("Application value requires its exact declared type.")


def _instant(value):
    _exact(value, datetime)
    return datetime.fromisoformat(_normalize_timestamp(value, "Application instant"))


@dataclass(frozen=True, slots=True, repr=False)
class J1ApplicationCommand:
    operation_id: str
    evaluation_id: str
    target: EvidenceAnchor
    min_confidence: Fraction
    min_probability_margin: Fraction
    occurred_at: datetime

    def __post_init__(self):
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
class FinancialObservation:
    support: ObservationSupport
    assessment: AllowanceAssessment | None = None

    def __post_init__(self):
        _exact(self.support, ObservationSupport)
        if self.support is ObservationSupport.ABSENT:
            raise ValueError(
                "Financial evidence is supported, unsupported or not assessed."
            )
        if self.support is ObservationSupport.SUPPORTED:
            _validate_allowance_value(self.assessment)
        elif self.assessment is not None:
            raise ValueError(
                "Unassessed/unsupported finances cannot contain an assessment."
            )


@dataclass(frozen=True, slots=True, repr=False)
class ContextObservation:
    support: ObservationSupport
    event_id: str | None = None
    context: RevisionContext | None = None

    def __post_init__(self):
        _exact(self.support, ObservationSupport)
        if self.event_id is not None:
            _validate_identifier(self.event_id)
        if self.support is ObservationSupport.SUPPORTED:
            _exact(self.context, RevisionContext)
            if self.event_id is None:
                raise ValueError("Supported context requires its immutable event.")
        elif self.context is not None or (
            self.event_id is not None
            and self.support is not ObservationSupport.UNSUPPORTED
        ):
            raise ValueError("Unproven context cannot retain a supported snapshot.")


@dataclass(frozen=True, slots=True, repr=False)
class J1CandidateObservation:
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

    def __post_init__(self):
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


def _rank(candidates):
    ordered = sorted(candidates, key=lambda item: item.evaluation_id)
    ordered.sort(key=lambda item: item.started_at, reverse=True)
    return tuple(ordered)


@dataclass(frozen=True, slots=True, repr=False)
class J1ApplicationSelection:
    target: EvidenceAnchor
    candidates: tuple[J1CandidateObservation, ...]
    selected_evaluation_id: str

    def __post_init__(self):
        _exact(self.target, EvidenceAnchor)
        _exact(self.candidates, tuple)
        for candidate in self.candidates:
            _exact(candidate, J1CandidateObservation)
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
class J1ApplicationAssessment:
    target: EvidenceAnchor
    outcome: AssessmentOutcome
    blocker: ApplicationBlocker | None
    source_status: ExecutionProvenanceStatus
    financial: FinancialObservation
    evidence_admission_event_id: str | None = None
    blocking_claim_id: str | None = None

    def __post_init__(self):
        _exact(self.target, EvidenceAnchor)
        _exact(self.outcome, AssessmentOutcome)
        _exact(self.source_status, ExecutionProvenanceStatus)
        _exact(self.financial, FinancialObservation)
        for value in (self.evidence_admission_event_id, self.blocking_claim_id):
            if value is not None:
                _validate_identifier(value)
        if self.outcome is AssessmentOutcome.READY:
            if (
                self.blocker is not None
                or self.source_status is not ExecutionProvenanceStatus.CAPTURED
                or self.evidence_admission_event_id is None
                or self.financial.support is not ObservationSupport.SUPPORTED
            ):
                raise ValueError(
                    "Ready application requires supported source, admission and finances."
                )
        else:
            _exact(self.blocker, ApplicationBlocker)
        if (self.blocking_claim_id is not None) != (
            self.blocker is ApplicationBlocker.IDENTITY_BLOCKED
        ) or self.blocking_claim_id == self.target.claim_id:
            raise ValueError("Identity blocker must identify another claim.")
        if (
            self.financial.support is ObservationSupport.UNSUPPORTED
            and self.blocker is not ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
        ):
            raise ValueError("Unsupported required finances must block explicitly.")
        if (
            self.blocker is ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
            and self.financial.support is not ObservationSupport.UNSUPPORTED
        ):
            raise ValueError("Financial blocker requires unsupported evidence.")
        expected = {
            ApplicationBlocker.SOURCE_UNPROVEN: ExecutionProvenanceStatus.ABSENT,
            ApplicationBlocker.SOURCE_UNSUPPORTED: ExecutionProvenanceStatus.UNSUPPORTED,
            ApplicationBlocker.SOURCE_PENDING: ExecutionProvenanceStatus.ADMITTED_ONLY,
            ApplicationBlocker.COMPLETED_UNATTESTED: ExecutionProvenanceStatus.COMPLETED_UNATTESTED,
        }.get(self.blocker)
        if expected is not None and self.source_status is not expected:
            raise ValueError("Source blocker contradicts its provenance observation.")


@dataclass(frozen=True, slots=True, repr=False)
class J1ApplicationFailure:
    kind: str
    reason: str

    def __post_init__(self):
        _exact(self.kind, str)
        _exact(self.reason, str)
        if self.kind == "RECORDED_FAILURE":
            _validate_failure_code(self.reason)
        else:
            ResponseInterpretationError(kind=self.kind, reason=self.reason)


_CORRECTIONS = {
    PolicyReason.J1_UNRELIABLE: RequestReason.J1_UNRELIABLE,
    PolicyReason.J1_INSUFFICIENT_INFORMATION: RequestReason.J1_INSUFFICIENT_INFORMATION,
    PolicyReason.J1_MIXED_ITEMS: RequestReason.J1_MIXED_ITEMS,
    PolicyReason.J1_CATEGORY_MISMATCH: RequestReason.J1_CATEGORY_MISMATCH,
}
_REFERRALS = frozenset(
    {
        PolicyReason.J1_UNCERTAIN_LIMIT_REACHED,
        PolicyReason.J1_RELIABLE_ITEM_LIMIT_REACHED,
        PolicyReason.J1_CATEGORY_LIMIT_REACHED,
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class J1ApplicationRecord:
    command: J1ApplicationCommand
    outcome: ApplicationOutcome
    reason: str
    before: RevisionState
    after: RevisionState
    context_before: ContextObservation
    context_after: ContextObservation
    selection: J1ApplicationSelection | None = None
    assessment: J1ApplicationAssessment | None = None
    recommendation: PolicyRecommendation | None = None
    failure: J1ApplicationFailure | None = None
    issued_context_event_id: str | None = None
    retired_context_event_id: str | None = None
    prior_semantic_decision_event_id: str | None = None
    terminal_decision_event_id: str | None = None
    recorded_handoff_anchor: EvidenceAnchor | None = None
    canonical_operation_id: str | None = None

    def __post_init__(self):
        _exact(self.command, J1ApplicationCommand)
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
            _exact(self.selection, J1ApplicationSelection)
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
            _exact(self.assessment, J1ApplicationAssessment)
            if self.assessment.target != self.command.target:
                raise ValueError("Assessment has another target.")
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
            and before_context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        ):
            raise ValueError("Open employee action cannot accept an application.")
        if self.recommendation is not None:
            _exact(self.recommendation, PolicyRecommendation)
        if self.failure is not None:
            _exact(self.failure, J1ApplicationFailure)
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
                or self.recommendation.action is not PolicyAction.CONTINUE_TO_J2
                or self.reason != PolicyReason.J1_MATCHING_COVERED_CATEGORY.value
                or self.recorded_handoff_anchor != self.after.anchor
            ):
                raise ValueError("Handoff requires a matching J1 recommendation.")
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
            elif (
                before_context is None
                or before_context.mode is not ContextMode.NO_EMPLOYEE_ACTION
                or self.before.reason_code != "TECHNICAL_FAILURE"
                or self.after.anchor.status != "HUMAN_REVIEW"
                or self.after.reason_code != PENDING_EVALUATION_REASON
            ):
                raise ValueError("State-changing handoff requires technical recovery.")
        elif self.recorded_handoff_anchor is not None or (
            self.recommendation is not None
            and self.recommendation.action is PolicyAction.CONTINUE_TO_J2
        ):
            raise ValueError("Applied outcomes cannot issue a handoff.")
        terminal = (
            self.recommendation is not None
            and self.recommendation.reason is PolicyReason.J1_OTHER
        )
        if self.before != self.after:
            a, b = self.before.anchor, self.after.anchor
            if (
                (a.claim_id, a.revision_id, a.evidence_version, a.state_version + 1)
                != (b.claim_id, b.revision_id, b.evidence_version, b.state_version)
                or self.before.counters != self.after.counters
                or self.after.question_event_id is not None
            ):
                raise ValueError(
                    "Application may advance only state, never evidence or counters."
                )
            if terminal:
                if (
                    self.after.anchor.status != "POLICY_RESTRICTION"
                    or self.after.reason_code != "J1_OTHER"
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
        if not terminal and (
            self.retired_context_event_id is not None
            or self.terminal_decision_event_id is not None
        ):
            raise ValueError(
                "Only semantic restriction retires terminal context authority."
            )
        if self.failure is not None:
            if (
                self.reason != "TECHNICAL_FAILURE"
                or self.after.anchor.status != "HUMAN_REVIEW"
                or self.after.reason_code != "TECHNICAL_FAILURE"
            ):
                raise ValueError("Failure application requires technical review.")
        elif self.reason != self.recommendation.reason.value:
            raise ValueError("Application reason contradicts recommendation.")

    def _issued_context_invariants(self):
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
        elif self.failure is not None or self.recommendation.reason in _REFERRALS:
            expected = "TECHNICAL_FAILURE" if self.failure else self.reason
            if (
                context.mode is not ContextMode.NO_EMPLOYEE_ACTION
                or self.after.anchor.status != "HUMAN_REVIEW"
                or self.after.reason_code != expected
            ):
                raise ValueError("Referral requires exact no-action review context.")
        elif self.recommendation.reason in _CORRECTIONS:
            reason = _CORRECTIONS[self.recommendation.reason]
            obligation = context.obligation
            if (
                self.after.anchor.status != "NEED_INFO"
                or self.after.reason_code not in ("FIELD_CORRECTION", reason.value)
                or context.mode is not ContextMode.OPEN_EMPLOYEE_ACTION
                or obligation.reason_code is not reason
                or obligation.origin_event_id != self.issued_context_event_id
                or obligation.origin_anchor != self.after.anchor
            ):
                raise ValueError(
                    "Correction requires its exact originating obligation."
                )
        else:
            raise ValueError("Application recommendation is outside J1 scope.")

    def _audit_invariants(self):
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
class J1ApplicationResult:
    record: J1ApplicationRecord
    replayed: bool
    next_step_anchor: EvidenceAnchor | None

    def __post_init__(self):
        _exact(self.record, J1ApplicationRecord)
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


def read_j1_application(connection, *, operation_id):
    """Corroborate historical application records; grants no present authority."""
    from expense_approval._j1_application_history import _read_application

    return _read_application(connection, operation_id=operation_id)


def apply_j1_outcome(
    connection, *, operation_id, evaluation_id, target, settings, occurred_at
):
    """Apply supported semantic J1 in a caller-owned short BEGIN IMMEDIATE.

    Results are provisional until outer commit. Technical referral and named
    retry recovery issuance are deferred and record NO_APPLICATION_AUTHORITY.
    A handoff is only an assertion for fresh J2 assessment, never permission.
    """
    from expense_approval._j1_application_store import _apply

    command = J1ApplicationCommand.from_settings(
        operation_id=operation_id,
        evaluation_id=evaluation_id,
        target=target,
        settings=settings,
        occurred_at=occurred_at,
    )
    return _apply(connection, command)


def encode_j1_application(record):
    from expense_approval._j1_application_codec import _encode_receipt

    return _encode_receipt(record)


def decode_j1_application(text):
    from expense_approval._j1_application_codec import _decode_receipt

    return _decode_receipt(text)
