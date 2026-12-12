"""Explicit employee component inability and pure Benefits Team guidance."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from expense_approval.decision_policy import PolicyReason
from expense_approval.revision_admission import RevisionState, _operation_id, _text
from expense_approval.revision_context import ContextMode, RevisionContext
from expense_approval.semantic_requests import EvidenceAnchor

REASON = "EMPLOYEE_COMPONENT_INABILITY"


class ComponentInabilityKind(StrEnum):
    COMPONENT_UNIDENTIFIABLE = "COMPONENT_UNIDENTIFIABLE"
    COMPONENT_AMOUNT_UNIDENTIFIABLE = "COMPONENT_AMOUNT_UNIDENTIFIABLE"
    INSEPARABLE_BUNDLE = "INSEPARABLE_BUNDLE"


class ComponentInabilityOutcome(StrEnum):
    REFERRED = "REFERRED"
    ALREADY_REFERRED = "ALREADY_REFERRED"
    STALE = "STALE"
    NOT_EDITABLE = "NOT_EDITABLE"
    ACTION_NOT_ALLOWED = "ACTION_NOT_ALLOWED"


class ComponentInabilityConflict(ValueError):
    """Operation identity belongs to another command or event family."""


class MalformedComponentInabilityHistory(ValueError):
    """Recognized receipt or its immutable associations are inconsistent."""


class UnsupportedComponentInabilityHistory(ValueError):
    """Receipt format/version cannot establish the required historical facts."""


@dataclass(frozen=True, slots=True)
class ComponentInabilityCommand:
    operation_id: str
    target: EvidenceAnchor
    context_event_id: str
    kind: ComponentInabilityKind

    def __post_init__(self):
        _operation_id(self.operation_id)
        _text(self.context_event_id)
        if type(self.target) is not EvidenceAnchor:
            raise TypeError("Inability requires an EvidenceAnchor.")
        if type(self.kind) is not ComponentInabilityKind:
            raise TypeError("Inability requires an explicit component inability kind.")


@dataclass(frozen=True, slots=True)
class ComponentInabilityRecord:
    command: ComponentInabilityCommand
    occurred_at: datetime
    outcome: ComponentInabilityOutcome
    reason: str
    before: RevisionState
    after: RevisionState
    context_before_event_id: str | None = None
    context_before: RevisionContext | None = None
    issued_context_event_id: str | None = None
    context_after: RevisionContext | None = None

    def __post_init__(self):
        if type(self.command) is not ComponentInabilityCommand:
            raise TypeError("Invalid inability command.")
        if type(self.outcome) is not ComponentInabilityOutcome:
            raise TypeError("Invalid inability outcome.")
        if (
            not isinstance(self.occurred_at, datetime)
            or self.occurred_at.utcoffset() is None
        ):
            raise ValueError("Inability time must be timezone aware.")
        for value in (self.before, self.after):
            if type(value) is not RevisionState:
                raise TypeError("Inability requires revision states.")
            if value.anchor.claim_id != self.command.target.claim_id:
                raise ValueError("Inability has another claim owner.")
        for identifier in (self.context_before_event_id, self.issued_context_event_id):
            if identifier is not None:
                _text(identifier)
        if (self.context_before is None) != (self.context_before_event_id is None):
            raise ValueError("Before-context requires its event identity.")
        for context in (self.context_before, self.context_after):
            if context is not None and type(context) is not RevisionContext:
                raise TypeError(
                    "Inability contexts must be immutable RevisionContext values."
                )
        if self.context_before is not None and self.context_before.state != self.before:
            raise ValueError("Before-context differs from observed state.")
        reasons = {
            ComponentInabilityOutcome.REFERRED: {REASON},
            ComponentInabilityOutcome.ALREADY_REFERRED: {
                "EMPLOYEE_COMPONENT_INABILITY_ALREADY_RECORDED"
            },
            ComponentInabilityOutcome.STALE: {"CURRENT_ANCHOR_CHANGED"},
            ComponentInabilityOutcome.NOT_EDITABLE: {"STATE_NOT_EDITABLE"},
            ComponentInabilityOutcome.ACTION_NOT_ALLOWED: {
                "CONTEXT_UNAVAILABLE",
                "CONTEXT_MISMATCH",
                "CONTEXT_UNVERIFIABLE",
            },
        }
        if self.reason not in reasons[self.outcome]:
            raise ValueError("Inability outcome and reason disagree.")
        stale = self.before.anchor != self.command.target
        if stale != (self.outcome is ComponentInabilityOutcome.STALE):
            raise ValueError("Inability stale outcome contradicts target.")
        editable = self.before.anchor.status in ("NEED_INFO", "HUMAN_REVIEW")
        if not stale and (not editable) != (
            self.outcome is ComponentInabilityOutcome.NOT_EDITABLE
        ):
            raise ValueError("Inability outcome contradicts editability.")
        if self.outcome is ComponentInabilityOutcome.REFERRED:
            expected = replace(
                self.before,
                anchor=replace(
                    self.before.anchor,
                    status="HUMAN_REVIEW",
                    state_version=self.before.anchor.state_version + 1,
                ),
                reason_code=REASON,
                question_event_id=None,
            )
            if self.after != expected or self.context_before is None:
                raise ValueError("Referral must preserve evidence and counters.")
            if self.context_before_event_id != self.command.context_event_id:
                raise ValueError("Referral must use the asserted current context.")
            expected_context = RevisionContext(
                expected,
                ContextMode.NO_EMPLOYEE_ACTION,
                None,
                None,
                self.context_before_event_id,
                self.context_before.last_semantic_decision_event_id,
            )
            if (
                self.context_after != expected_context
                or self.issued_context_event_id is None
            ):
                raise ValueError("Referral requires its exact successor context.")
        elif (
            self.after != self.before
            or self.context_after is not None
            or self.issued_context_event_id is not None
        ):
            raise ValueError("Audit-only inability cannot change state/context.")
        if self.outcome is ComponentInabilityOutcome.ALREADY_REFERRED and (
            self.before.reason_code != REASON
            or self.before.anchor.status != "HUMAN_REVIEW"
            or self.context_before is None
            or self.context_before.mode is not ContextMode.NO_EMPLOYEE_ACTION
            or self.context_before_event_id != self.command.context_event_id
        ):
            raise ValueError("Already-referred requires a current inability referral.")


@dataclass(frozen=True, slots=True)
class ComponentInabilityResult:
    record: ComponentInabilityRecord
    replayed: bool

    def __post_init__(self):
        if (
            type(self.record) is not ComponentInabilityRecord
            or type(self.replayed) is not bool
        ):
            raise TypeError("Invalid inability result.")


def report_component_inability(
    connection,
    *,
    operation_id: str,
    target: EvidenceAnchor,
    context_event_id: str,
    kind: ComponentInabilityKind,
    occurred_at: datetime,
) -> ComponentInabilityResult:
    """Explicit assertion in caller-owned BEGIN IMMEDIATE; provisional until commit.

    No matching obligation is required. Time is stored metadata, excluded from
    replay identity. No provider, revision, response count or execution permission.
    """
    from expense_approval._employee_action_store import report

    command = ComponentInabilityCommand(operation_id, target, context_event_id, kind)
    return report(connection, command, occurred_at)


def read_component_inability(
    connection, *, operation_id: str
) -> ComponentInabilityRecord:
    """Read historical facts in a caller-owned snapshot, never renew authority."""
    from expense_approval._employee_action_store import read

    return read(connection, operation_id)


def benefits_team_guidance(
    *, status: str | None, reason_code: str | None
) -> str | None:
    """Describe a current/historical referral; never grant action permission.

    Pass the claim's status and reason, not an orchestration stop code. This
    helper reads no persistence and does not modify receipts or lifecycle state.
    """
    if status == "HUMAN_REVIEW" and reason_code in (
        "TECHNICAL_FAILURE",
        PolicyReason.J1_UNCERTAIN_LIMIT_REACHED,
        PolicyReason.J1_RELIABLE_ITEM_LIMIT_REACHED,
        PolicyReason.J1_CATEGORY_LIMIT_REACHED,
        PolicyReason.J2_INCONSISTENT,
        PolicyReason.J2_SEMANTIC_LIMIT_REACHED,
        REASON,
    ):
        return "Please get in touch with the Benefits Team."
    return None
