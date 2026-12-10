"""Serialized local final processing; values alone establish no authority."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from expense_approval import j2_application as j2
from expense_approval.allowance_policy import AllowanceOutcome, assess_allowance
from expense_approval.historical_j1 import J1HistoryOutcome, J1HistoryResolution
from expense_approval.revision_admission import RevisionState, _operation_id
from expense_approval.semantic_execution import ExecutionEvidence
from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier
from expense_approval.settings import Settings


class FinalProcessingConflict(ValueError):
    """An operation identity belongs to another command or event family."""


class MalformedFinalProcessingHistory(ValueError):
    """Recognized required persisted facts are contradictory."""


class UnsupportedFinalProcessingHistory(ValueError):
    """Required historical facts cannot be safely interpreted."""


class FinalOutcome(StrEnum):
    PROCESSABLE = "PROCESSABLE"
    POLICY_RESTRICTION = "POLICY_RESTRICTION"
    STALE = "STALE"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"


class FinalReturnKind(StrEnum):
    RECORDED = "RECORDED"
    EXACT_REPLAY = "EXACT_REPLAY"
    CANONICAL_RETURN = "CANONICAL_RETURN"
    EXISTING_PROCESSABLE = "EXISTING_PROCESSABLE"


class PopulationPresence(StrEnum):
    ABSENT = "ABSENT"
    PRESENT = "PRESENT"
    UNESTABLISHED = "UNESTABLISHED"


class SelectionSupport(StrEnum):
    ESTABLISHED = "ESTABLISHED"
    UNSUPPORTED = "UNSUPPORTED"
    NOT_REQUIRED = "NOT_REQUIRED"
    NOT_ASSESSED = "NOT_ASSESSED"


class ProvenanceSupport(StrEnum):
    UNPROVEN = "UNPROVEN"
    UNSUPPORTED = "UNSUPPORTED"


TERMINAL = frozenset((FinalOutcome.PROCESSABLE, FinalOutcome.POLICY_RESTRICTION))
BLOCKERS = frozenset(
    (
        "NOT_SUPPORTED_HANDOFF",
        "HANDOFF_UNSUPPORTED",
        "CURRENT_EVIDENCE_UNSUPPORTED",
        "CONTEXT_UNPROVEN",
        "EMPLOYEE_ACTION_REQUIRED",
        "NO_PROCESSING_AUTHORITY",
        "THRESHOLDS_CHANGED",
        "J1_PREREQUISITE_UNSUPPORTED",
        "J1_SELECTION_CHANGED",
        "J1_PREREQUISITE_NOT_SATISFIED",
        "FINANCIAL_EVIDENCE_UNSUPPORTED",
        "CANDIDATE_ARBITRATION_UNSUPPORTED",
        "RECOVERY_NOT_ENABLED",
    )
)
_LOCAL_BLOCKERS = frozenset(
    (
        "CURRENT_EVIDENCE_UNSUPPORTED",
        "CONTEXT_UNPROVEN",
        "EMPLOYEE_ACTION_REQUIRED",
        "NO_PROCESSING_AUTHORITY",
    )
)
_J1_BLOCKERS = frozenset(
    (
        "J1_PREREQUISITE_UNSUPPORTED",
        "J1_SELECTION_CHANGED",
        "J1_PREREQUISITE_NOT_SATISFIED",
    )
)
_SEMANTIC_BLOCKERS = _J1_BLOCKERS | {"THRESHOLDS_CHANGED"}


@dataclass(frozen=True, slots=True, repr=False)
class FinalProcessingCommand:
    operation_id: str
    handoff_operation_id: str
    target: EvidenceAnchor
    min_confidence: Fraction
    min_probability_margin: Fraction
    occurred_at: datetime

    def __post_init__(self):
        # Share the exact established operation/threshold/time normalization.
        validated = j2.J2ApplicationCommand(
            self.operation_id,
            self.handoff_operation_id,
            self.target,
            self.min_confidence,
            self.min_probability_margin,
            self.occurred_at,
        )
        _operation_id(self.handoff_operation_id)
        object.__setattr__(self, "occurred_at", validated.occurred_at)

    @classmethod
    def from_settings(
        cls, *, operation_id, handoff_operation_id, target, settings, occurred_at
    ):
        command = j2.J2ApplicationCommand.from_settings(
            operation_id=operation_id,
            evaluation_id=handoff_operation_id,
            target=target,
            settings=settings,
            occurred_at=occurred_at,
        )
        return cls(
            operation_id,
            handoff_operation_id,
            target,
            command.min_confidence,
            command.min_probability_margin,
            command.occurred_at,
        )


@dataclass(frozen=True, slots=True, repr=False)
class CandidateInventory:
    target: EvidenceAnchor
    stage: str
    presence: PopulationPresence
    completeness: j2.ObservationSupport
    selection_support: SelectionSupport
    candidates: tuple[j2.J2CandidateObservation, ...]
    selected_evaluation_id: str | None = None
    member_evaluation_ids: tuple[str, ...] = ()

    def __post_init__(self):
        j2._exact(self.target, EvidenceAnchor)
        if self.stage not in ("SOURCE_ANCHOR", "RESULT_ANCHOR"):
            raise ValueError("Invalid arbitration stage.")
        j2._exact(self.presence, PopulationPresence)
        j2._exact(self.completeness, j2.ObservationSupport)
        j2._exact(self.selection_support, SelectionSupport)
        j2._exact(self.candidates, tuple)
        j2._exact(self.member_evaluation_ids, tuple)
        for identifier in self.member_evaluation_ids:
            _validate_identifier(identifier)
        if len(set(self.member_evaluation_ids)) != len(self.member_evaluation_ids):
            raise ValueError("Duplicate population member.")
        for candidate in self.candidates:
            j2._exact(candidate, j2.J2CandidateObservation)
            if candidate.target != self.target:
                raise ValueError("Candidate belongs to another anchor.")
        if self.member_evaluation_ids:
            observed = {c.evaluation_id for c in self.candidates}
            members = set(self.member_evaluation_ids)
            if (
                self.stage != "RESULT_ANCHOR"
                or not observed.issubset(members)
                or (
                    self.completeness is j2.ObservationSupport.SUPPORTED
                    and observed != members
                )
            ):
                raise ValueError("Population members differ from result candidates.")
        if len({c.evaluation_id for c in self.candidates}) != len(self.candidates):
            raise ValueError("Duplicate candidate identity.")
        if self.completeness not in (
            j2.ObservationSupport.SUPPORTED,
            j2.ObservationSupport.UNSUPPORTED,
        ):
            raise ValueError("Inventory completeness must be assessed.")
        if self.presence is PopulationPresence.ABSENT:
            if (
                self.candidates
                or self.member_evaluation_ids
                or self.completeness is not j2.ObservationSupport.SUPPORTED
            ):
                raise ValueError("Absence requires a complete empty population.")
        elif self.presence is PopulationPresence.PRESENT:
            if not (self.candidates or self.member_evaluation_ids):
                raise ValueError("Presence requires an affirmative member.")
        elif (
            self.candidates
            or self.member_evaluation_ids
            or self.completeness is not j2.ObservationSupport.UNSUPPORTED
        ):
            raise ValueError("Unestablished population requires unsupported evidence.")
        if self.selection_support is SelectionSupport.ESTABLISHED:
            if (
                self.completeness is not j2.ObservationSupport.SUPPORTED
                or not self.candidates
                or self.candidates != j2._rank(self.candidates)
                or self.selected_evaluation_id != self.candidates[0].evaluation_id
            ):
                raise ValueError(
                    "Selection requires a complete deterministically ranked inventory."
                )
        elif self.selected_evaluation_id is not None:
            raise ValueError("Unestablished selection cannot name a winner.")
        if (
            self.selection_support is SelectionSupport.UNSUPPORTED
            and self.completeness is not j2.ObservationSupport.UNSUPPORTED
        ):
            raise ValueError("Unsupported selection requires unsupported arbitration.")
        if self.stage == "RESULT_ANCHOR" and self.selection_support is not (
            SelectionSupport.UNSUPPORTED
            if self.presence is PopulationPresence.UNESTABLISHED
            else SelectionSupport.NOT_REQUIRED
        ):
            raise ValueError("Result population never selects a winner.")


@dataclass(frozen=True, slots=True, repr=False)
class FinalAuthorityAssessment:
    support: j2.ObservationSupport
    blocker: str | None = None
    evidence_admission_event_id: str | None = None
    saved_j1_evaluation_id: str | None = None
    current_j1: J1HistoryResolution | None = None

    def __post_init__(self):
        j2._exact(self.support, j2.ObservationSupport)
        if self.current_j1 is not None:
            j2._exact(self.current_j1, J1HistoryResolution)
        if self.support not in (
            j2.ObservationSupport.SUPPORTED,
            j2.ObservationSupport.UNSUPPORTED,
        ):
            raise ValueError("Authority assessment must be reached.")
        if self.support is j2.ObservationSupport.SUPPORTED:
            if (
                self.blocker is not None
                or self.evidence_admission_event_id is None
                or self.saved_j1_evaluation_id is None
                or self.current_j1 is None
                or not self.current_j1.satisfies_j2_prerequisite
                or self.current_j1.selected_evaluation_id != self.saved_j1_evaluation_id
            ):
                raise ValueError("Ready semantic authority requires exact admitted J1.")
        elif self.blocker not in _LOCAL_BLOCKERS | _SEMANTIC_BLOCKERS:
            raise ValueError("Blocked authority requires a known blocker.")
        if self.saved_j1_evaluation_id is None:
            raise ValueError(
                "Reached authority requires the original selected J1 identity."
            )
        if (
            self.blocker != "CURRENT_EVIDENCE_UNSUPPORTED"
            and self.evidence_admission_event_id is None
        ):
            raise ValueError(
                "This authority stage requires supported evidence admission."
            )
        if self.blocker in _LOCAL_BLOCKERS | {"THRESHOLDS_CHANGED"}:
            if self.current_j1 is not None:
                raise ValueError("This blocker precedes J1 renewal.")
        elif self.current_j1 is None:
            raise ValueError("Reached J1 stage requires its retained resolution.")
        if self.blocker in _J1_BLOCKERS:
            resolution = self.current_j1
            unsupported = resolution.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE
            if self.blocker == "J1_PREREQUISITE_UNSUPPORTED":
                valid = unsupported
            elif self.blocker == "J1_SELECTION_CHANGED":
                valid = (
                    not unsupported
                    and resolution.selected_evaluation_id != self.saved_j1_evaluation_id
                )
            else:
                valid = (
                    not unsupported
                    and resolution.selected_evaluation_id == self.saved_j1_evaluation_id
                    and not resolution.satisfies_j2_prerequisite
                )
            if not valid:
                raise ValueError("J1 blocker contradicts the retained resolution.")
        for value in (self.evidence_admission_event_id, self.saved_j1_evaluation_id):
            if value is not None:
                _validate_identifier(value)


@dataclass(frozen=True, slots=True, repr=False)
class FinalProcessingRecord:
    command: FinalProcessingCommand
    outcome: FinalOutcome
    reason: str
    before: RevisionState
    after: RevisionState
    handoff: j2.J2ApplicationRecord | None
    context_before: j2.ContextObservation
    context_after: j2.ContextObservation
    evidence: ExecutionEvidence | None = None
    source_inventory: CandidateInventory | None = None
    authority: FinalAuthorityAssessment | None = None
    duplicate_support: j2.ObservationSupport = j2.ObservationSupport.NOT_ASSESSED
    blocking_claim_id: str | None = None
    financial: j2.FinancialObservation = j2.FinancialObservation(
        j2.ObservationSupport.NOT_ASSESSED
    )
    retired_context_event_id: str | None = None
    terminal_decision_event_id: str | None = None
    result_inventory: CandidateInventory | None = None

    def __post_init__(self):
        for value, kind in (
            (self.command, FinalProcessingCommand),
            (self.outcome, FinalOutcome),
            (self.before, RevisionState),
            (self.after, RevisionState),
            (self.context_before, j2.ContextObservation),
            (self.context_after, j2.ContextObservation),
            (self.financial, j2.FinancialObservation),
            (self.duplicate_support, j2.ObservationSupport),
        ):
            j2._exact(value, kind)
        owner = self.command.target.claim_id
        if self.before.anchor.claim_id != owner or self.after.anchor.claim_id != owner:
            raise ValueError("Final operation has contradictory ownership.")
        if self.handoff is not None:
            j2._exact(self.handoff, j2.J2ApplicationRecord)
            if (
                self.handoff.command.operation_id != self.command.handoff_operation_id
                or self.handoff.command.target.claim_id != owner
            ):
                raise ValueError("Handoff identity or owner differs.")
            if self.command.occurred_at < self.handoff.command.occurred_at:
                raise ValueError("Final operation precedes its handoff.")
        if self.source_inventory is not None:
            j2._exact(self.source_inventory, CandidateInventory)
            if (
                self.handoff is None
                or self.source_inventory.target != self.handoff.command.target
                or self.source_inventory.stage != "SOURCE_ANCHOR"
            ):
                raise ValueError("Source inventory differs from handoff.")
        if self.authority is not None:
            j2._exact(self.authority, FinalAuthorityAssessment)
            if (
                self.authority.current_j1 is not None
                and self.authority.current_j1.target_anchor != self.before.anchor
            ):
                raise ValueError("J1 assessment targets another state.")
            if (
                self.handoff is None
                or self.handoff.outcome is not j2.ApplicationOutcome.HANDOFF
            ):
                raise ValueError("Reached authority requires a supported handoff.")
            if (
                self.authority.saved_j1_evaluation_id
                != self.handoff.assessment.saved_j1_evaluation_id
                or (
                    self.authority.evidence_admission_event_id is not None
                    and self.authority.evidence_admission_event_id
                    != self.handoff.assessment.evidence_admission_event_id
                )
            ):
                raise ValueError(
                    "Authority associations differ from original admission."
                )
            if self.authority.current_j1 is not None and (
                self.authority.current_j1.min_confidence,
                self.authority.current_j1.min_probability_margin,
            ) != (self.command.min_confidence, self.command.min_probability_margin):
                raise ValueError("Renewed J1 must use the effective thresholds.")
        if self.evidence is not None:
            j2._exact(self.evidence, ExecutionEvidence)
        if self.blocking_claim_id is not None:
            _validate_identifier(self.blocking_claim_id)
            if (
                self.blocking_claim_id == owner
                or self.duplicate_support is not j2.ObservationSupport.SUPPORTED
            ):
                raise ValueError("Duplicate must name a distinct supported owner.")
        reasons = {
            FinalOutcome.PROCESSABLE: {"FINAL_CHECKS_PASSED"},
            FinalOutcome.POLICY_RESTRICTION: {
                "FINAL_DUPLICATE_CONFLICT",
                "FINAL_ALLOWANCE_EXCEEDED",
            },
            FinalOutcome.STALE: {
                "CURRENT_ANCHOR_CHANGED",
                "STATE_NOT_ELIGIBLE",
                "HANDOFF_ANCHOR_MISMATCH",
            },
            FinalOutcome.SUPERSEDED: {
                "SOURCE_J2_SELECTION_CHANGED",
                "RESULT_ANCHOR_ATTEMPT_PRESENT",
            },
            FinalOutcome.BLOCKED: BLOCKERS,
        }
        if self.reason not in reasons[self.outcome]:
            raise ValueError("Invalid final outcome/reason pairing.")
        if self.duplicate_support not in (
            j2.ObservationSupport.NOT_ASSESSED,
            j2.ObservationSupport.SUPPORTED,
        ):
            raise ValueError("Invalid duplicate observation support.")
        if (
            self.reason == "CURRENT_ANCHOR_CHANGED"
            and self.before.anchor == self.command.target
        ):
            raise ValueError("Changed-anchor audit requires unequal coordinates.")
        if self.reason == "STATE_NOT_ELIGIBLE" and (
            self.before.anchor != self.command.target
            or self.before.anchor.status in (None, "NEED_INFO", "HUMAN_REVIEW")
        ):
            raise ValueError(
                "Ineligible-state audit requires matching terminal coordinates."
            )
        if self.reason == "HANDOFF_ANCHOR_MISMATCH" and (
            self.before.anchor != self.command.target
            or self.handoff is None
            or self.handoff.recorded_handoff_anchor == self.before.anchor
        ):
            raise ValueError(
                "Handoff-mismatch audit requires distinct handoff coordinates."
            )
        if self.outcome is not FinalOutcome.STALE and (
            self.before.anchor != self.command.target
            or self.before.anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW")
        ):
            raise ValueError(
                "Nonstale processing requires matching editable coordinates."
            )
        terminal = self.outcome in TERMINAL
        if terminal:
            if (
                self.handoff is None
                or self.handoff.outcome is not j2.ApplicationOutcome.HANDOFF
                or self.before.anchor != self.command.target
                or self.handoff.after != self.before
                or self.before.anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW")
                or self.before.question_event_id is not None
                or self.evidence is None
                or self.authority is None
                or self.authority.support is not j2.ObservationSupport.SUPPORTED
                or self.source_inventory is None
                or self.source_inventory.selected_evaluation_id
                != self.handoff.command.evaluation_id
                or self.duplicate_support is not j2.ObservationSupport.SUPPORTED
            ):
                raise ValueError("Terminal processing requires full current authority.")
            if self.context_before != self.handoff.context_after:
                raise ValueError(
                    "Terminal processing requires the exact handoff result context."
                )
            if (
                self.authority.saved_j1_evaluation_id
                != self.handoff.assessment.saved_j1_evaluation_id
                or self.authority.evidence_admission_event_id
                != self.handoff.assessment.evidence_admission_event_id
                or (self.command.min_confidence, self.command.min_probability_margin)
                != (
                    self.handoff.command.min_confidence,
                    self.handoff.command.min_probability_margin,
                )
                or (
                    self.authority.current_j1.min_confidence,
                    self.authority.current_j1.min_probability_margin,
                )
                != (self.command.min_confidence, self.command.min_probability_margin)
            ):
                raise ValueError(
                    "Terminal semantic authority differs from original admission or effective settings."
                )
            a, b = self.before, self.after
            if (
                b.anchor.claim_id,
                b.anchor.revision_id,
                b.anchor.evidence_version,
                b.anchor.state_version,
                b.anchor.status,
                b.reason_code,
                b.counters,
                b.question_event_id,
            ) != (
                a.anchor.claim_id,
                a.anchor.revision_id,
                a.anchor.evidence_version,
                a.anchor.state_version + 1,
                self.outcome.value,
                self.reason,
                a.counters,
                None,
            ):
                raise ValueError("Invalid terminal state delta.")
            if (
                self.context_after
                != j2.ContextObservation(j2.ObservationSupport.ABSENT)
                or self.context_before.support
                not in (j2.ObservationSupport.SUPPORTED, j2.ObservationSupport.ABSENT)
                or self.retired_context_event_id != self.context_before.event_id
                or self.terminal_decision_event_id != self.command.operation_id
            ):
                raise ValueError("Terminal context disposition differs.")
            if self.reason == "FINAL_DUPLICATE_CONFLICT":
                if (
                    self.blocking_claim_id is None
                    or self.financial.support is not j2.ObservationSupport.NOT_ASSESSED
                ):
                    raise ValueError(
                        "Duplicate restriction precedes financial assessment."
                    )
            else:
                if (
                    self.blocking_claim_id is not None
                    or self.financial.support is not j2.ObservationSupport.SUPPORTED
                ):
                    raise ValueError(
                        "Financial finality requires supported finances and no duplicate."
                    )
                deficient = (
                    self.financial.assessment.outcome
                    is AllowanceOutcome.EXCEEDS_ALLOWANCE
                )
                if deficient != (self.outcome is FinalOutcome.POLICY_RESTRICTION):
                    raise ValueError("Financial outcome contradicts lifecycle outcome.")
        else:
            if (
                self.before != self.after
                or self.context_before != self.context_after
                or self.retired_context_event_id is not None
                or self.terminal_decision_event_id is not None
            ):
                raise ValueError("Audit-only final operation cannot issue effects.")
            expected_finance = (
                j2.ObservationSupport.UNSUPPORTED
                if self.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
                else j2.ObservationSupport.NOT_ASSESSED
            )
            if self.financial.support is not expected_finance:
                raise ValueError("Invalid audit financial observation.")
            if self.reason == "SOURCE_J2_SELECTION_CHANGED" and (
                self.source_inventory is None
                or self.source_inventory.selection_support
                is not SelectionSupport.ESTABLISHED
                or self.source_inventory.selected_evaluation_id
                == self.handoff.command.evaluation_id
            ):
                raise ValueError(
                    "Supersession requires an affirmative different selection."
                )
            if self.reason == "CANDIDATE_ARBITRATION_UNSUPPORTED" and (
                (
                    self.source_inventory is None
                    or self.source_inventory.selection_support
                    is not SelectionSupport.UNSUPPORTED
                )
                and (
                    self.result_inventory is None
                    or self.result_inventory.presence
                    is not PopulationPresence.UNESTABLISHED
                )
            ):
                raise ValueError("Arbitration blocker requires unsupported selection.")
            if self.outcome in (FinalOutcome.STALE, FinalOutcome.SUPERSEDED) and (
                self.authority is not None
                or self.duplicate_support is not j2.ObservationSupport.NOT_ASSESSED
                or self.blocking_claim_id is not None
            ):
                raise ValueError(
                    "Early audit cannot contain later authority observations."
                )
            if self.outcome is FinalOutcome.STALE and self.source_inventory is not None:
                raise ValueError("Stale audit does not arbitrate candidates.")
            if (
                self.outcome is FinalOutcome.STALE
                and self.context_before.support
                is not j2.ObservationSupport.NOT_ASSESSED
            ):
                raise ValueError("Stale audit precedes local context assessment.")
            if (
                self.reason
                in (
                    "HANDOFF_UNSUPPORTED",
                    "NOT_SUPPORTED_HANDOFF",
                    "RECOVERY_NOT_ENABLED",
                    "CANDIDATE_ARBITRATION_UNSUPPORTED",
                )
                and self.authority is not None
            ):
                raise ValueError("Authority was not reached at this blocker.")
            if self.reason == "HANDOFF_UNSUPPORTED" and self.handoff is not None:
                raise ValueError("Unsupported handoff cannot be a supported record.")
            if self.reason == "NOT_SUPPORTED_HANDOFF" and (
                self.handoff is None
                or self.handoff.outcome is j2.ApplicationOutcome.HANDOFF
            ):
                raise ValueError(
                    "Wrong-handoff blocker requires a supported nonhandoff record."
                )
            if self.reason == "RECOVERY_NOT_ENABLED" and (
                self.handoff is None
                or self.handoff.outcome is not j2.ApplicationOutcome.HANDOFF
                or self.handoff.before == self.handoff.after
            ):
                raise ValueError("Recovery blocker requires a recovery handoff.")
            if (
                self.authority is not None
                and self.reason != "FINANCIAL_EVIDENCE_UNSUPPORTED"
                and self.authority.blocker != self.reason
            ):
                raise ValueError("Blocked outcome differs from authority blocker.")
            if (
                self.authority is not None
                and self.reason not in _LOCAL_BLOCKERS
                and (
                    self.source_inventory is None
                    or self.handoff is None
                    or self.source_inventory.selected_evaluation_id
                    != self.handoff.command.evaluation_id
                )
            ):
                raise ValueError("Authority requires affirmative source selection.")
            if self.reason in _LOCAL_BLOCKERS | _SEMANTIC_BLOCKERS:
                if (
                    self.authority is None
                    or self.authority.support is not j2.ObservationSupport.UNSUPPORTED
                    or self.authority.blocker != self.reason
                ):
                    raise ValueError(
                        "Authority-stage blocker requires its reached assessment."
                    )
                if self.context_before.support is j2.ObservationSupport.NOT_ASSESSED:
                    raise ValueError(
                        "Current authority stage must retain its context observation."
                    )
                if self.reason in _LOCAL_BLOCKERS and self.source_inventory is not None:
                    raise ValueError("Current authority blocker precedes arbitration.")
                if self.reason in _SEMANTIC_BLOCKERS:
                    if (
                        self.context_before.support
                        not in (
                            j2.ObservationSupport.ABSENT,
                            j2.ObservationSupport.SUPPORTED,
                        )
                        or self.context_before != self.handoff.context_after
                    ):
                        raise ValueError(
                            "Semantic blockers require established local authority."
                        )
                    equal = (
                        self.command.min_confidence,
                        self.command.min_probability_margin,
                    ) == (
                        self.handoff.command.min_confidence,
                        self.handoff.command.min_probability_margin,
                    )
                    if equal == (self.reason == "THRESHOLDS_CHANGED"):
                        raise ValueError(
                            "Semantic blocker contradicts threshold-stage ordering."
                        )
                if (
                    self.reason == "CONTEXT_UNPROVEN"
                    and self.context_before.support
                    not in (
                        j2.ObservationSupport.UNSUPPORTED,
                        j2.ObservationSupport.SUPPORTED,
                    )
                ):
                    raise ValueError(
                        "Unproven context needs an unsupported observation or unproven lineage."
                    )
                if (
                    self.reason == "EMPLOYEE_ACTION_REQUIRED"
                    and self.before.question_event_id is None
                    and (
                        self.context_before.context is None
                        or self.context_before.context.mode.value
                        != "OPEN_EMPLOYEE_ACTION"
                    )
                ):
                    raise ValueError(
                        "Employee-action blocker needs an outstanding action."
                    )
                if self.reason == "NO_PROCESSING_AUTHORITY":
                    if self.context_before.support not in (
                        j2.ObservationSupport.ABSENT,
                        j2.ObservationSupport.SUPPORTED,
                    ):
                        raise ValueError(
                            "Unsupported context is an earlier context blocker."
                        )
                    wrong_mode = (
                        self.context_before.context is not None
                        and self.context_before.context.mode.value
                        != "AWAITING_EVALUATION"
                    )
                    if (
                        not wrong_mode
                        and self.context_before == self.handoff.context_after
                    ):
                        raise ValueError(
                            "No-authority blocker needs a known context mismatch or ineligible mode."
                        )
            if self.reason in ("HANDOFF_UNSUPPORTED", "NOT_SUPPORTED_HANDOFF"):
                if (
                    self.source_inventory is not None
                    or self.context_before.support
                    is not j2.ObservationSupport.NOT_ASSESSED
                ):
                    raise ValueError(
                        "Handoff blocker precedes local authority and arbitration."
                    )
            if self.reason in (
                "RECOVERY_NOT_ENABLED",
                "CANDIDATE_ARBITRATION_UNSUPPORTED",
                "SOURCE_J2_SELECTION_CHANGED",
                "RESULT_ANCHOR_ATTEMPT_PRESENT",
            ):
                if (
                    self.handoff is None
                    or self.handoff.outcome is not j2.ApplicationOutcome.HANDOFF
                    or self.context_before.support
                    not in (
                        j2.ObservationSupport.ABSENT,
                        j2.ObservationSupport.SUPPORTED,
                    )
                    or self.context_before != self.handoff.context_after
                    or self.handoff.after != self.before
                ):
                    raise ValueError(
                        "Boundary/arbitration outcomes require established current local authority."
                    )
                if (
                    self.reason == "RECOVERY_NOT_ENABLED"
                    and self.source_inventory is not None
                ):
                    raise ValueError(
                        "Temporary recovery boundary precedes arbitration."
                    )
            if (
                self.reason != "FINANCIAL_EVIDENCE_UNSUPPORTED"
                and self.duplicate_support is not j2.ObservationSupport.NOT_ASSESSED
            ):
                raise ValueError("Earlier blocker cannot retain duplicate assessment.")
            if self.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED" and (
                self.authority is None
                or self.authority.support is not j2.ObservationSupport.SUPPORTED
                or self.duplicate_support is not j2.ObservationSupport.SUPPORTED
                or self.blocking_claim_id is not None
            ):
                raise ValueError(
                    "Unsupported finance is reached only after semantic and duplicate gates."
                )
        recovery = (
            self.handoff is not None and self.handoff.before != self.handoff.after
        )
        if self.result_inventory is not None:
            j2._exact(self.result_inventory, CandidateInventory)
            result = self.result_inventory
            if (
                not recovery
                or self.handoff.outcome is not j2.ApplicationOutcome.HANDOFF
                or result.stage != "RESULT_ANCHOR"
                or result.target != self.handoff.after.anchor
                or self.handoff.after != self.before
                or self.context_before != self.handoff.context_after
                or self.source_inventory is None
                or self.source_inventory.selection_support
                is not SelectionSupport.ESTABLISHED
                or self.source_inventory.selected_evaluation_id
                != self.handoff.command.evaluation_id
            ):
                raise ValueError(
                    "Result inventory requires established recovery source and current context."
                )
            if result.presence is PopulationPresence.PRESENT:
                valid = self.reason == "RESULT_ANCHOR_ATTEMPT_PRESENT"
            elif result.presence is PopulationPresence.UNESTABLISHED:
                valid = self.reason == "CANDIDATE_ARBITRATION_UNSUPPORTED"
            else:
                valid = terminal or self.reason in _SEMANTIC_BLOCKERS | {
                    "FINANCIAL_EVIDENCE_UNSUPPORTED"
                }
            if not valid:
                raise ValueError(
                    "Result population contradicts processing stage/outcome."
                )
        elif self.reason == "RESULT_ANCHOR_ATTEMPT_PRESENT" or (
            recovery
            and (
                terminal
                or self.reason
                in _SEMANTIC_BLOCKERS | {"FINANCIAL_EVIDENCE_UNSUPPORTED"}
            )
        ):
            raise ValueError(
                "Recovery assessment requires an affirmatively absent result population."
            )
        if (
            self.context_before.context is not None
            and self.context_before.context.state != self.before
        ):
            raise ValueError("Observed context differs from before state.")
        if self.financial.assessment is not None and self.evidence is not None:
            f, e = self.financial.assessment, self.evidence
            if f != assess_allowance(
                e.category, e.invoice_date, e.requested_reimbursement, f.consumed
            ):
                raise ValueError("Financial assessment differs from accepted evidence.")


@dataclass(frozen=True, slots=True, repr=False)
class ExistingProcessableObservation:
    state: RevisionState
    evidence: ExecutionEvidence
    provenance: ProvenanceSupport

    def __post_init__(self):
        j2._exact(self.state, RevisionState)
        j2._exact(self.evidence, ExecutionEvidence)
        j2._exact(self.provenance, ProvenanceSupport)
        if (
            self.state.anchor.status != "PROCESSABLE"
            or self.state.question_event_id is not None
        ):
            raise ValueError(
                "Existing-result observation must be coherently processable."
            )


@dataclass(frozen=True, slots=True, repr=False)
class FinalProcessingResult:
    command: FinalProcessingCommand
    kind: FinalReturnKind
    record: FinalProcessingRecord | None = None
    existing: ExistingProcessableObservation | None = None

    def __post_init__(self):
        j2._exact(self.command, FinalProcessingCommand)
        j2._exact(self.kind, FinalReturnKind)
        if self.kind is FinalReturnKind.EXISTING_PROCESSABLE:
            j2._exact(self.existing, ExistingProcessableObservation)
            if (
                self.record is not None
                or self.existing.state.anchor.claim_id != self.command.target.claim_id
            ):
                raise ValueError("Existing observation cannot invent a receipt.")
        else:
            j2._exact(self.record, FinalProcessingRecord)
            if (
                self.existing is not None
                or self.record.before.anchor.claim_id != self.command.target.claim_id
            ):
                raise ValueError("Result belongs to another claim.")
            if self.kind is FinalReturnKind.CANONICAL_RETURN:
                if self.record.outcome not in TERMINAL:
                    raise ValueError("Canonical return requires terminal receipt.")
            elif self.record.command != self.command:
                raise ValueError("Replay/record command differs.")


def finalize_claim(
    connection: sqlite3.Connection,
    *,
    operation_id,
    handoff_operation_id,
    target,
    settings: Settings,
    occurred_at,
):
    """Own BEGIN IMMEDIATE through commit; reject nested/pending caller work."""
    from expense_approval._final_processing_store import _finalize

    command = FinalProcessingCommand.from_settings(
        operation_id=operation_id,
        handoff_operation_id=handoff_operation_id,
        target=target,
        settings=settings,
        occurred_at=occurred_at,
    )
    return _finalize(connection, command)


def read_final_processing(connection, *, operation_id):
    """Corroborate historical facts in a caller-owned consistent snapshot."""
    from expense_approval._final_processing_history import _read

    return _read(connection, operation_id=operation_id)


def encode_final_processing(record):
    from expense_approval._final_processing_codec import _encode_receipt

    return _encode_receipt(record)


def decode_final_processing(text):
    from expense_approval._final_processing_codec import _decode_receipt

    return _decode_receipt(text)
