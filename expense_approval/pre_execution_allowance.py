"""One guarded financial restriction before a required semantic execution."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from expense_approval.j1_application import _exact, _instant
from expense_approval.revision_admission import RevisionState, _operation_id
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    PrerequisiteReason,
    SemanticPrerequisiteAssessment,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    _validate_identifier,
    _validate_question_kind,
)
from expense_approval.semantic_responses import _settings_threshold
from expense_approval.settings import Settings

REASON = "PRE_EXECUTION_ALLOWANCE_EXCEEDED"


class PreExecutionRestrictionConflict(ValueError):
    """An operation ID identifies a different command or event family."""


class MalformedPreExecutionRestrictionHistory(ValueError):
    """Recognized persisted restriction facts contradict their contract."""


class UnsupportedPreExecutionRestrictionHistory(ValueError):
    """Required restriction history uses an unsupported receipt revision."""


class RestrictionOutcome(StrEnum):
    RESTRICTED = "RESTRICTED"
    STALE = "STALE"
    BLOCKED = "BLOCKED"
    NOT_REQUIRED = "NOT_REQUIRED"


@dataclass(frozen=True, slots=True, repr=False)
class PreExecutionRestrictionCommand:
    operation_id: str
    target: EvidenceAnchor
    question_kind: str
    retry_evaluation_id: str | None
    min_confidence: Fraction
    min_probability_margin: Fraction
    occurred_at: datetime

    def __post_init__(self):
        _operation_id(self.operation_id)
        _exact(self.target, EvidenceAnchor)
        _validate_question_kind(self.question_kind)
        if self.retry_evaluation_id is not None:
            _validate_identifier(self.retry_evaluation_id)
        for name in ("min_confidence", "min_probability_margin"):
            value = getattr(self, name)
            _exact(value, Fraction)
            if not 0 <= value <= 1 or _settings_threshold(float(value), name) != value:
                raise ValueError(
                    "Restriction thresholds must retain effective Settings."
                )
        object.__setattr__(self, "occurred_at", _instant(self.occurred_at))


@dataclass(frozen=True, slots=True, repr=False)
class PreExecutionRestrictionRecord:
    command: PreExecutionRestrictionCommand
    outcome: RestrictionOutcome
    reason: str
    before: RevisionState
    after: RevisionState
    assessment: SemanticPrerequisiteAssessment | None = None
    retired_context_event_id: str | None = None

    def __post_init__(self):
        _exact(self.command, PreExecutionRestrictionCommand)
        _exact(self.outcome, RestrictionOutcome)
        _exact(self.before, RevisionState)
        _exact(self.after, RevisionState)
        c, a = self.command, self.assessment
        if self.before.anchor.claim_id != c.target.claim_id:
            raise ValueError("Restriction has another claim owner.")
        if self.outcome is RestrictionOutcome.STALE:
            if (
                a is not None
                or self.before.anchor == c.target
                or self.reason != "CURRENT_ANCHOR_CHANGED"
            ):
                raise ValueError("Stale restriction must observe a changed anchor.")
        else:
            _exact(a, SemanticPrerequisiteAssessment)
            if (
                self.before.anchor != c.target
                or a.target_anchor != c.target
                or a.question_kind != c.question_kind
                or a.retry_evaluation_id != c.retry_evaluation_id
                or (a.min_confidence, a.min_probability_margin)
                != (c.min_confidence, c.min_probability_margin)
            ):
                raise ValueError("Restriction assessment differs from its command.")
            deficient = a.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED
            eligible = a.outcome is PrerequisiteOutcome.ELIGIBLE
            expected = (
                RestrictionOutcome.RESTRICTED
                if deficient
                else RestrictionOutcome.NOT_REQUIRED
                if eligible
                else RestrictionOutcome.BLOCKED
            )
            if self.outcome is not expected or self.reason != (
                REASON if deficient else a.reason_code.value
            ):
                raise ValueError(
                    "Restriction outcome contradicts reached prerequisites."
                )
        if self.outcome is RestrictionOutcome.RESTRICTED:
            expected_before = (
                a.context.context.state
                if a.context
                else RevisionState(c.target, None, a.admission.counters, None)
            )
            if self.before != expected_before:
                raise ValueError("Restriction before-state differs from its authority.")
            expected_after = replace(
                self.before,
                anchor=replace(
                    c.target,
                    status="POLICY_RESTRICTION",
                    state_version=c.target.state_version + 1,
                ),
                reason_code=REASON,
                question_event_id=None,
            )
            if self.after != expected_after or self.retired_context_event_id != (
                a.context.event_id if a.context else None
            ):
                raise ValueError(
                    "Restriction must preserve evidence and counters and retire its context."
                )
        elif self.after != self.before or self.retired_context_event_id is not None:
            raise ValueError(
                "Audit-only restriction cannot change state or retire context."
            )


@dataclass(frozen=True, slots=True, repr=False)
class PreExecutionRestrictionResult:
    record: PreExecutionRestrictionRecord
    replayed: bool

    def __post_init__(self):
        _exact(self.record, PreExecutionRestrictionRecord)
        _exact(self.replayed, bool)


def restrict_pre_execution_allowance(
    connection,
    *,
    operation_id,
    target,
    question_kind,
    settings: Settings,
    occurred_at,
    retry_evaluation_id=None,
):
    """Own a short serialized transaction; no result escapes before commit.

    Only renewed ALLOWANCE_EXCEEDED permits a transition. Other findings are
    immutable audit results, not execution authority. Replay never reassesses.
    """
    from expense_approval._pre_execution_allowance_store import restrict

    _exact(settings, Settings)
    command = PreExecutionRestrictionCommand(
        operation_id,
        target,
        question_kind,
        retry_evaluation_id,
        _settings_threshold(settings.jev_min_confidence, "jev_min_confidence"),
        _settings_threshold(
            settings.jev_min_probability_margin, "jev_min_probability_margin"
        ),
        occurred_at,
    )
    return restrict(connection, command, settings)


def read_pre_execution_restriction(connection, *, operation_id):
    """Read corroborated historical facts in a caller-owned snapshot."""
    from expense_approval._pre_execution_allowance_store import read

    return read(connection, operation_id)
