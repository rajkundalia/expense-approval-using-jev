"""Read-only semantic prerequisites and immutable snapshot-bound findings.

Construction validates local relationships, never database origin, admission or
durable execution permission. Favorable findings describe one caller snapshot.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from fractions import Fraction
from typing import Literal

from expense_approval.allowance_policy import AllowanceAssessment, AllowanceOutcome
from expense_approval.clock import business_date
from expense_approval.historical_j1 import (
    J1HistoryOutcome,
    J1HistoryResolution,
    resolve_historical_j1,
)
from expense_approval.initial_admission import _validate_allowance_value
from expense_approval.revision_admission import RevisionAction, RevisionCounters
from expense_approval.revision_context import ContextMode, RevisionContext
from expense_approval.semantic_requests import (
    ConstructedRequest,
    EvidenceAnchor,
    _validate_identifier,
    _validate_question_kind,
    build_semantic_request,
)
from expense_approval.semantic_responses import ResponseInterpretationError
from expense_approval.settings import Settings


class PrerequisiteAnchorConflict(ValueError):
    """The asserted target differs from the caller-snapshot current anchor."""


class MalformedSemanticPrerequisiteHistory(ValueError):
    """Recognized required persisted history is malformed or contradictory."""


class PrerequisiteMode(StrEnum):
    FRESH = "FRESH"
    TECHNICAL_RETRY = "TECHNICAL_RETRY"


class PrerequisiteOutcome(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    INELIGIBLE = "INELIGIBLE"
    UNSUPPORTED_EVIDENCE = "UNSUPPORTED_EVIDENCE"


class PrerequisiteReason(StrEnum):
    FRESH_PREREQUISITES_MET = "FRESH_PREREQUISITES_MET"
    RETRY_PREREQUISITES_MET = "RETRY_PREREQUISITES_MET"
    CURRENT_STATE_INELIGIBLE = "CURRENT_STATE_INELIGIBLE"
    EMPLOYEE_RESPONSE_REQUIRED = "EMPLOYEE_RESPONSE_REQUIRED"
    NO_EVALUATION_OBLIGATION = "NO_EVALUATION_OBLIGATION"
    IDENTITY_BLOCKED = "IDENTITY_BLOCKED"
    ALLOWANCE_EXCEEDED = "ALLOWANCE_EXCEEDED"
    RETRY_WITNESS_NOT_FOUND = "RETRY_WITNESS_NOT_FOUND"
    RETRY_TARGET_MISMATCH = "RETRY_TARGET_MISMATCH"
    RETRY_NOT_TECHNICAL_FAILURE = "RETRY_NOT_TECHNICAL_FAILURE"
    RETRY_STALE = "RETRY_STALE"
    RETRY_ROLE_INELIGIBLE = "RETRY_ROLE_INELIGIBLE"
    RETRY_PROFILE_INCOMPATIBLE = "RETRY_PROFILE_INCOMPATIBLE"
    J1_PREREQUISITE_NOT_SATISFIED = "J1_PREREQUISITE_NOT_SATISFIED"
    ADMISSION_UNPROVEN = "ADMISSION_UNPROVEN"
    ADMISSION_FORMAT_UNSUPPORTED = "ADMISSION_FORMAT_UNSUPPORTED"
    CURRENT_EVIDENCE_UNSUPPORTED = "CURRENT_EVIDENCE_UNSUPPORTED"
    CONTEXT_UNPROVEN = "CONTEXT_UNPROVEN"
    CONTEXT_FORMAT_UNSUPPORTED = "CONTEXT_FORMAT_UNSUPPORTED"
    RETRY_CONTEXT_UNPROVEN = "RETRY_CONTEXT_UNPROVEN"
    RETRY_SNAPSHOT_UNSUPPORTED = "RETRY_SNAPSHOT_UNSUPPORTED"
    J1_PREREQUISITE_UNSUPPORTED = "J1_PREREQUISITE_UNSUPPORTED"


def _instant(value: datetime) -> None:
    if type(value) is not datetime:
        raise TypeError("Timestamp must be a datetime.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must be aware.")


def _ids(value: tuple[str, ...]) -> None:
    if type(value) is not tuple:
        raise TypeError("Examined identifiers require an immutable tuple.")
    for identifier in value:
        _validate_identifier(identifier)
    if len(set(value)) != len(value):
        raise ValueError("Examined identifiers cannot repeat.")


@dataclass(frozen=True, slots=True, repr=False)
class PrerequisiteAdmissionReference:
    event_id: str
    action: str
    original_after_anchor: EvidenceAnchor
    original_submitted_at: datetime
    original_submission_date: date
    counters: RevisionCounters

    def __post_init__(self) -> None:
        _validate_identifier(self.event_id)
        if type(self.action) is not str or self.action not in (
            "INITIAL_ADMISSION",
            *(action.value for action in RevisionAction),
        ):
            raise ValueError("Admission reference requires a supported action.")
        if type(self.original_after_anchor) is not EvidenceAnchor:
            raise TypeError("Original admission coordinates require an EvidenceAnchor.")
        _instant(self.original_submitted_at)
        if type(self.original_submission_date) is not date:
            raise TypeError("Original submission date must be a date.")
        if (
            business_date(lambda: self.original_submitted_at)
            != self.original_submission_date
        ):
            raise ValueError("Original submission date contradicts its instant.")
        if type(self.counters) is not RevisionCounters:
            raise TypeError("Admission counters require RevisionCounters.")
        if self.action == "INITIAL_ADMISSION" and (
            self.original_after_anchor.evidence_version != 1
            or self.original_after_anchor.state_version != 1
            or self.original_after_anchor.status is not None
            or self.counters != RevisionCounters(0, 0, 0, 0)
        ):
            raise ValueError(
                "Initial admission reference must retain its original state."
            )
        if self.action != "INITIAL_ADMISSION" and (
            self.original_after_anchor.status not in ("NEED_INFO", "HUMAN_REVIEW")
            or self.original_after_anchor.evidence_version <= 1
            or self.original_after_anchor.state_version <= 1
        ):
            raise ValueError(
                "Revision admission reference requires accepted editable revision coordinates."
            )


@dataclass(frozen=True, slots=True, repr=False)
class PrerequisiteContextReference:
    event_id: str
    context: RevisionContext

    def __post_init__(self) -> None:
        _validate_identifier(self.event_id)
        if type(self.context) is not RevisionContext:
            raise TypeError("Context reference requires a RevisionContext.")


@dataclass(frozen=True, slots=True, repr=False)
class PrerequisiteRetryReference:
    evaluation_id: str
    source_anchor: EvidenceAnchor
    question_kind: str
    question_revision: str
    model_version: str
    started_at: datetime
    completed_at: datetime | None
    write_disposition: str | None
    failure_kind: str | None = None
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        for identifier in (
            self.evaluation_id,
            self.question_revision,
            self.model_version,
        ):
            _validate_identifier(identifier)
        if type(self.source_anchor) is not EvidenceAnchor:
            raise TypeError("Retry source requires an EvidenceAnchor.")
        _validate_question_kind(self.question_kind)
        _instant(self.started_at)
        if self.completed_at is not None:
            _instant(self.completed_at)
            if self.completed_at < self.started_at:
                raise ValueError("Completion precedes start.")
        if self.write_disposition not in (None, "APPLIED", "STALE", "DIAGNOSTIC"):
            raise ValueError("Unknown retry disposition.")
        if (self.failure_kind is None) != (self.failure_reason is None):
            raise ValueError("Failure kind and reason must be present together.")
        if self.failure_kind is not None:
            if self.completed_at is None:
                raise ValueError(
                    "Unfinished witness cannot carry a failure classification."
                )
            if self.failure_kind == "RECORDED_FAILURE":
                from expense_approval.evaluation_store import _validate_failure_code

                _validate_failure_code(self.failure_reason)
            else:
                ResponseInterpretationError(
                    kind=self.failure_kind, reason=self.failure_reason
                )
        if self.completed_at is None and self.write_disposition is not None:
            raise ValueError("Unfinished witness cannot carry a disposition.")


_ELIGIBLE = frozenset(
    {
        PrerequisiteReason.FRESH_PREREQUISITES_MET,
        PrerequisiteReason.RETRY_PREREQUISITES_MET,
    }
)
_UNSUPPORTED = frozenset(
    {
        reason
        for reason in PrerequisiteReason
        if reason.value.endswith(("UNSUPPORTED", "UNPROVEN"))
    }
)
_J1_STAGE = frozenset(
    {
        PrerequisiteReason.J1_PREREQUISITE_NOT_SATISFIED,
        PrerequisiteReason.J1_PREREQUISITE_UNSUPPORTED,
    }
)
_FINANCIAL_STAGE = (
    _ELIGIBLE
    | _J1_STAGE
    | {PrerequisiteReason.IDENTITY_BLOCKED, PrerequisiteReason.ALLOWANCE_EXCEEDED}
)
_RETRY_REASONS = frozenset(
    {reason for reason in PrerequisiteReason if reason.value.startswith("RETRY_")}
)


@dataclass(frozen=True, slots=True, repr=False)
class SemanticPrerequisiteAssessment:
    target_anchor: EvidenceAnchor
    question_kind: str
    mode: PrerequisiteMode
    min_confidence: Fraction
    min_probability_margin: Fraction
    outcome: PrerequisiteOutcome
    reason_code: PrerequisiteReason
    retry_evaluation_id: str | None = None
    examined_admission_event_ids: tuple[str, ...] = ()
    examined_context_event_ids: tuple[str, ...] = ()
    admission: PrerequisiteAdmissionReference | None = None
    context: PrerequisiteContextReference | None = None
    retry: PrerequisiteRetryReference | None = None
    blocking_claim_id: str | None = None
    allowance: AllowanceAssessment | None = None
    historical_j1: J1HistoryResolution | None = None
    request: ConstructedRequest | None = None

    def __post_init__(self) -> None:
        if type(self.target_anchor) is not EvidenceAnchor:
            raise TypeError("Target requires an EvidenceAnchor.")
        _validate_question_kind(self.question_kind)
        if (
            type(self.mode) is not PrerequisiteMode
            or type(self.outcome) is not PrerequisiteOutcome
            or type(self.reason_code) is not PrerequisiteReason
        ):
            raise TypeError("Mode, outcome and reason require controlled enums.")
        for threshold in (self.min_confidence, self.min_probability_margin):
            if type(threshold) is not Fraction:
                raise TypeError("Thresholds must be exact Fractions.")
            if not 0 <= threshold <= 1:
                raise ValueError("Thresholds must be within [0, 1].")
        expected = (
            PrerequisiteOutcome.ELIGIBLE
            if self.reason_code in _ELIGIBLE
            else PrerequisiteOutcome.UNSUPPORTED_EVIDENCE
            if self.reason_code in _UNSUPPORTED
            else PrerequisiteOutcome.INELIGIBLE
        )
        if self.outcome is not expected:
            raise ValueError("Outcome and reason disagree.")
        retry_mode = self.mode is PrerequisiteMode.TECHNICAL_RETRY
        if retry_mode != (self.retry_evaluation_id is not None):
            raise ValueError("Retry selector must match mode.")
        if retry_mode:
            _validate_identifier(self.retry_evaluation_id)
        if self.reason_code in _RETRY_REASONS and not retry_mode:
            raise ValueError("Retry reasons require retry mode.")
        if (
            self.reason_code is PrerequisiteReason.FRESH_PREREQUISITES_MET
            and retry_mode
        ):
            raise ValueError("Fresh result cannot use retry mode.")
        _ids(self.examined_admission_event_ids)
        _ids(self.examined_context_event_ids)
        self._validate_references()
        if (
            self.reason_code
            in (
                PrerequisiteReason.ADMISSION_UNPROVEN,
                PrerequisiteReason.ADMISSION_FORMAT_UNSUPPORTED,
            )
            and self.admission is not None
        ):
            raise ValueError(
                "Unproven admission cannot retain a corroborated reference."
            )
        if (
            self.reason_code
            in (
                PrerequisiteReason.CONTEXT_UNPROVEN,
                PrerequisiteReason.CONTEXT_FORMAT_UNSUPPORTED,
            )
            and self.context is not None
        ):
            raise ValueError("Unproven context cannot retain a corroborated reference.")
        eligible = self.outcome is PrerequisiteOutcome.ELIGIBLE
        if eligible != (self.request is not None):
            raise ValueError("Only eligible results retain a request.")
        if eligible:
            if (
                type(self.request) is not ConstructedRequest
                or self.request.anchor != self.target_anchor
                or self.request.question_kind != self.question_kind
            ):
                raise ValueError("Request must match target and question kind.")
        if self.reason_code in _FINANCIAL_STAGE:
            if self.admission is None:
                raise ValueError("Later stages require corroborated admission.")
            if self.target_anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
                raise ValueError("Later stages require nonterminal current state.")
            if (
                self.admission.action != "INITIAL_ADMISSION"
                or self.admission.original_after_anchor != self.target_anchor
            ) and self.context is None:
                raise ValueError("Later state requires corroborated context.")
            if self.context is not None and self.context.context.mode in (
                ContextMode.OPEN_EMPLOYEE_ACTION,
                ContextMode.TERMINAL_RESTRICTION,
            ):
                raise ValueError("Blocking context cannot reach later stages.")
            if (
                not retry_mode
                and self.context is not None
                and self.context.context.mode is ContextMode.NO_EMPLOYEE_ACTION
            ):
                raise ValueError("Fresh assessment requires an evaluation obligation.")
            if retry_mode and self.retry is None:
                raise ValueError("Retry later stages require a corroborated witness.")
            if retry_mode:
                source = self.retry.source_anchor
                if (
                    (source.claim_id, source.revision_id, source.evidence_version)
                    != (
                        self.target_anchor.claim_id,
                        self.target_anchor.revision_id,
                        self.target_anchor.evidence_version,
                    )
                    or source.state_version > self.target_anchor.state_version
                    or source.status not in (None, "NEED_INFO", "HUMAN_REVIEW")
                    or self.retry.question_kind != self.question_kind
                    or self.retry.completed_at is None
                    or self.retry.failure_kind is None
                    or self.retry.write_disposition in ("STALE", "DIAGNOSTIC")
                ):
                    raise ValueError(
                        "Later stages require an applicable technical-failure witness."
                    )
        financial = self.reason_code in (
            _ELIGIBLE | _J1_STAGE | {PrerequisiteReason.ALLOWANCE_EXCEEDED}
        )
        if financial != (self.allowance is not None):
            raise ValueError("Allowance presence must match the reached stage.")
        if self.allowance is not None:
            _validate_allowance_value(self.allowance)
            if (
                self.request is not None
                and self.request.selected_category is not self.allowance.category
            ):
                raise ValueError(
                    "Request category contradicts current financial assessment."
                )
            if (self.allowance.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE) != (
                self.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED
            ):
                raise ValueError("Allowance finding contradicts reason.")
        if (self.blocking_claim_id is not None) != (
            self.reason_code is PrerequisiteReason.IDENTITY_BLOCKED
        ):
            raise ValueError("Identity blocker must match reason.")
        if self.blocking_claim_id is not None:
            _validate_identifier(self.blocking_claim_id)
            if self.blocking_claim_id == self.target_anchor.claim_id:
                raise ValueError("Claim cannot block itself.")
        needs_history = self.reason_code in _J1_STAGE or (
            eligible and self.question_kind == "J2"
        )
        if needs_history != (self.historical_j1 is not None):
            raise ValueError("J1 history presence must match the reached stage.")
        if self.historical_j1 is not None:
            history = self.historical_j1
            if (
                type(history) is not J1HistoryResolution
                or self.question_kind != "J2"
                or history.target_anchor != self.target_anchor
                or history.min_confidence != self.min_confidence
                or history.min_probability_margin != self.min_probability_margin
            ):
                raise ValueError("J1 resolution must preserve target and thresholds.")
            mapped = (
                PrerequisiteReason.J1_PREREQUISITE_UNSUPPORTED
                if history.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE
                else PrerequisiteReason.J1_PREREQUISITE_NOT_SATISFIED
                if not history.satisfies_j2_prerequisite
                else self.reason_code
            )
            if mapped is not self.reason_code or (
                eligible != history.satisfies_j2_prerequisite
            ):
                raise ValueError(
                    "J1 prerequisite mapping contradicts retained resolution."
                )

    def _validate_references(self) -> None:
        target = self.target_anchor
        if self.admission is not None:
            if type(self.admission) is not PrerequisiteAdmissionReference:
                raise TypeError("Admission requires its immutable reference.")
            source = self.admission.original_after_anchor
            if (
                source.claim_id != target.claim_id
                or source.revision_id != target.revision_id
                or source.evidence_version != target.evidence_version
                or source.state_version > target.state_version
            ):
                raise ValueError(
                    "Admission must identify current evidence with non-later original state."
                )
            if self.admission.event_id not in self.examined_admission_event_ids:
                raise ValueError("Admission must be among examined events.")
        if self.context is not None:
            if type(self.context) is not PrerequisiteContextReference:
                raise TypeError("Context requires its immutable reference.")
            if (
                self.context.context.state.anchor != target
                or self.context.event_id not in self.examined_context_event_ids
            ):
                raise ValueError("Context must match target and examined events.")
        if self.retry is not None:
            if type(self.retry) is not PrerequisiteRetryReference:
                raise TypeError("Retry requires its immutable reference.")
            if (
                self.mode is not PrerequisiteMode.TECHNICAL_RETRY
                or self.retry.evaluation_id != self.retry_evaluation_id
            ):
                raise ValueError("Retry must match its selector and mode.")
        if self.reason_code is PrerequisiteReason.EMPLOYEE_RESPONSE_REQUIRED and (
            self.context is None
            or self.context.context.mode is not ContextMode.OPEN_EMPLOYEE_ACTION
        ):
            raise ValueError("Employee-response blocker requires an open context.")
        if (
            self.reason_code is PrerequisiteReason.CURRENT_STATE_INELIGIBLE
            and target.status in (None, "NEED_INFO", "HUMAN_REVIEW")
        ):
            raise ValueError("Current-state blocker requires a terminal state.")
        if self.reason_code is PrerequisiteReason.NO_EVALUATION_OBLIGATION and (
            self.context is None
            or self.context.context.mode is not ContextMode.NO_EMPLOYEE_ACTION
            or self.mode is not PrerequisiteMode.FRESH
        ):
            raise ValueError(
                "No-obligation blocker requires fresh mode and no-action context."
            )


def assess_semantic_prerequisites(
    connection: sqlite3.Connection,
    *,
    target: EvidenceAnchor,
    question_kind: Literal["J1", "J2"],
    settings: Settings,
    retry_evaluation_id: str | None = None,
) -> SemanticPrerequisiteAssessment:
    """Assess current prerequisites in one explicit caller-owned transaction.

    Requires standard text decoding; deferred read transactions suffice. Reuses
    admission/context corroboration and renewed deterministic eligibility before
    constructing current request material and, for J2 only, resolving J1 history.
    No writes, transaction control or connection-setting changes occur. Pending
    caller work may be observed. A favorable result is an observation in this
    snapshot, never execution authorization or a guarantee of future allowance.
    """
    # The private implementation depends on the contracts above.
    from expense_approval._semantic_prerequisite_eligibility import _assess_eligibility

    facts = _assess_eligibility(
        connection,
        target=target,
        question_kind=question_kind,
        settings=settings,
        retry_evaluation_id=retry_evaluation_id,
    )
    reason = facts.reason
    request = history = None
    if reason is None:
        request = build_semantic_request(
            connection, claim_id=target.claim_id, question_kind=question_kind
        )
        if question_kind == "J2":
            history = resolve_historical_j1(
                connection, target=target, settings=settings
            )
            if history.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE:
                reason = PrerequisiteReason.J1_PREREQUISITE_UNSUPPORTED
            elif not history.satisfies_j2_prerequisite:
                reason = PrerequisiteReason.J1_PREREQUISITE_NOT_SATISFIED
        if reason is None:
            reason = (
                PrerequisiteReason.RETRY_PREREQUISITES_MET
                if facts.mode is PrerequisiteMode.TECHNICAL_RETRY
                else PrerequisiteReason.FRESH_PREREQUISITES_MET
            )
    outcome = (
        PrerequisiteOutcome.ELIGIBLE
        if reason in _ELIGIBLE
        else PrerequisiteOutcome.UNSUPPORTED_EVIDENCE
        if reason in _UNSUPPORTED
        else PrerequisiteOutcome.INELIGIBLE
    )
    snapshot = facts.snapshot
    return SemanticPrerequisiteAssessment(
        target_anchor=target,
        question_kind=facts.question_kind,
        mode=facts.mode,
        min_confidence=facts.min_confidence,
        min_probability_margin=facts.min_probability_margin,
        outcome=outcome,
        reason_code=reason,
        retry_evaluation_id=facts.examined_retry_evaluation_id,
        examined_admission_event_ids=snapshot.examined_admission_event_ids,
        examined_context_event_ids=snapshot.examined_context_event_ids,
        admission=snapshot.admission,
        context=snapshot.context,
        retry=facts.retry,
        blocking_claim_id=facts.blocking_claim_id,
        allowance=facts.allowance,
        historical_j1=history,
        request=request if outcome is PrerequisiteOutcome.ELIGIBLE else None,
    )
