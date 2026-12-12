"""Revision-admission values and durable admission/replay interface."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from expense_approval.allowance_policy import AllowanceAssessment, AllowanceOutcome
from expense_approval.initial_admission import (
    ValidationIssue,
    _validate_allowance_value,
)
from expense_approval.semantic_requests import EvidenceAnchor


class RevisionAction(StrEnum):
    ORDINARY_CORRECTION = "ORDINARY_CORRECTION"
    UNCERTAIN_ITEM_RESPONSE = "UNCERTAIN_ITEM_RESPONSE"
    RELIABLE_ITEM_RESPONSE = "RELIABLE_ITEM_RESPONSE"
    CATEGORY_RESPONSE = "CATEGORY_RESPONSE"
    SEMANTIC_RESPONSE = "SEMANTIC_RESPONSE"


class RevisionOutcome(StrEnum):
    ADMITTED = "ADMITTED"
    INVALID = "INVALID"
    DUPLICATE_CONFLICT = "DUPLICATE_CONFLICT"
    STALE = "STALE"
    NOT_EDITABLE = "NOT_EDITABLE"
    ACTION_NOT_ALLOWED = "ACTION_NOT_ALLOWED"
    LIMIT_REACHED = "LIMIT_REACHED"
    POLICY_RESTRICTION = "POLICY_RESTRICTION"


class RevisionReason(StrEnum):
    REVISION_ADMISSION_PASSED = "REVISION_ADMISSION_PASSED"
    INVALID_FIELDS = "INVALID_FIELDS"
    INVALID_INVOICE_DATE = "INVALID_INVOICE_DATE"
    IDENTITY_ALREADY_OWNED = "IDENTITY_ALREADY_OWNED"
    EXPECTED_STATE_MISMATCH = "EXPECTED_STATE_MISMATCH"
    STATE_NOT_EDITABLE = "STATE_NOT_EDITABLE"
    ACTION_CONTEXT_MISMATCH = "ACTION_CONTEXT_MISMATCH"
    PROTECTED_FIELDS_CHANGED = "PROTECTED_FIELDS_CHANGED"
    CONTEXT_UNAVAILABLE = "CONTEXT_UNAVAILABLE"
    CONTEXT_MISMATCH = "CONTEXT_MISMATCH"
    CONTEXT_UNVERIFIABLE = "CONTEXT_UNVERIFIABLE"
    RESPONSE_OPPORTUNITY_EXHAUSTED = "RESPONSE_OPPORTUNITY_EXHAUSTED"
    REVISION_ALLOWANCE_EXCEEDED = "REVISION_ALLOWANCE_EXCEEDED"


PENDING_EVALUATION_REASON = "REVISION_ADMITTED_PENDING_EVALUATION"
COUNTER_NAMES = (
    "uncertain_item_corrections",
    "reliable_item_corrections",
    "category_corrections",
    "semantic_responses",
)
ACTION_COUNTER = {
    RevisionAction.UNCERTAIN_ITEM_RESPONSE: "uncertain_item_corrections",
    RevisionAction.RELIABLE_ITEM_RESPONSE: "reliable_item_corrections",
    RevisionAction.CATEGORY_RESPONSE: "category_corrections",
    RevisionAction.SEMANTIC_RESPONSE: "semantic_responses",
}
COUNTER_LIMITS = (1, 1, 2, 2)


def _text(value: str) -> None:
    if type(value) is not str:
        raise TypeError("Text must be a built-in string.")
    if not value.strip():
        raise ValueError("Text must be nonblank.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Text must be UTF-8 encodable.") from None


def _operation_id(value: str) -> None:
    _text(value)
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError("Operation ID must be a canonical UUID4.") from None
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Operation ID must be a canonical UUID4.")


@dataclass(frozen=True, slots=True, repr=False)
class RevisionCounters:
    uncertain_item_corrections: int
    reliable_item_corrections: int
    category_corrections: int
    semantic_responses: int

    def __post_init__(self) -> None:
        for name, maximum in zip(COUNTER_NAMES, COUNTER_LIMITS, strict=True):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError("Counters must be built-in integers.")
            if not 0 <= value <= maximum:
                raise ValueError("Counter exceeds its recorded domain.")


@dataclass(frozen=True, slots=True, repr=False)
class RevisionState:
    """Recorded coordinates; construction does not establish database provenance."""

    anchor: EvidenceAnchor
    reason_code: str | None
    counters: RevisionCounters
    question_event_id: str | None

    def __post_init__(self) -> None:
        if type(self.anchor) is not EvidenceAnchor:
            raise TypeError("State requires an EvidenceAnchor.")
        if type(self.counters) is not RevisionCounters:
            raise TypeError("State requires RevisionCounters.")
        for value in (self.reason_code, self.question_event_id):
            if value is not None:
                _text(value)


_REASONS = {
    RevisionOutcome.ADMITTED: {RevisionReason.REVISION_ADMISSION_PASSED},
    RevisionOutcome.INVALID: {
        RevisionReason.INVALID_FIELDS,
        RevisionReason.INVALID_INVOICE_DATE,
    },
    RevisionOutcome.DUPLICATE_CONFLICT: {RevisionReason.IDENTITY_ALREADY_OWNED},
    RevisionOutcome.STALE: {RevisionReason.EXPECTED_STATE_MISMATCH},
    RevisionOutcome.NOT_EDITABLE: {RevisionReason.STATE_NOT_EDITABLE},
    RevisionOutcome.ACTION_NOT_ALLOWED: {
        RevisionReason.ACTION_CONTEXT_MISMATCH,
        RevisionReason.PROTECTED_FIELDS_CHANGED,
        RevisionReason.CONTEXT_UNAVAILABLE,
        RevisionReason.CONTEXT_MISMATCH,
        RevisionReason.CONTEXT_UNVERIFIABLE,
    },
    RevisionOutcome.LIMIT_REACHED: {RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED},
    RevisionOutcome.POLICY_RESTRICTION: {RevisionReason.REVISION_ALLOWANCE_EXCEEDED},
}


@dataclass(frozen=True, slots=True, repr=False)
class RevisionAdmissionResult:
    """Historical result value, provisional until commit; never execution authority.

    These checks enforce local result relationships, including the approved U/C
    accounting. Replay additionally verifies immutable receipt/history bindings.
    """

    operation_id: str
    action: RevisionAction
    outcome: RevisionOutcome
    reason_code: RevisionReason
    before: RevisionState
    after: RevisionState
    expected_anchor: EvidenceAnchor
    attempted_revision_id: str | None
    context_before_event_id: str | None
    context_after_event_id: str | None
    allowance: AllowanceAssessment | None = None
    validation_issues: tuple[ValidationIssue, ...] = ()
    replayed: bool = False

    def __post_init__(self) -> None:
        _operation_id(self.operation_id)
        for value, expected in (
            (self.action, RevisionAction),
            (self.outcome, RevisionOutcome),
            (self.reason_code, RevisionReason),
            (self.before, RevisionState),
            (self.after, RevisionState),
            (self.expected_anchor, EvidenceAnchor),
        ):
            if type(value) is not expected:
                raise TypeError("Invalid revision result value type.")
        if self.reason_code not in _REASONS[self.outcome]:
            raise ValueError("Revision outcome and reason do not match.")
        for identifier in (
            self.attempted_revision_id,
            self.context_before_event_id,
            self.context_after_event_id,
        ):
            if identifier is not None:
                _text(identifier)
        if type(self.replayed) is not bool or type(self.validation_issues) is not tuple:
            raise TypeError("Invalid replay flag or issues.")
        if any(type(issue) is not ValidationIssue for issue in self.validation_issues):
            raise TypeError("Issues must contain ValidationIssue values.")
        if bool(self.validation_issues) != (self.outcome is RevisionOutcome.INVALID):
            raise ValueError("Only invalid outcomes require validation issues.")
        before, after = self.before.anchor, self.after.anchor
        if not before.claim_id == after.claim_id == self.expected_anchor.claim_id:
            raise ValueError("Result anchors must belong to one claim.")
        guards_match = (
            before.status == self.expected_anchor.status
            and before.evidence_version == self.expected_anchor.evidence_version
            and before.state_version == self.expected_anchor.state_version
        )
        if (self.outcome is RevisionOutcome.STALE) == guards_match:
            raise ValueError("Stale outcome must agree with expected guards.")
        editable = before.status in ("NEED_INFO", "HUMAN_REVIEW")
        if self.outcome is RevisionOutcome.NOT_EDITABLE:
            if editable:
                raise ValueError("Not-editable result requires an ineligible state.")
        elif self.outcome is not RevisionOutcome.STALE and not editable:
            raise ValueError("Fresh revision outcomes require an editable state.")
        revision_required = self.outcome in {
            RevisionOutcome.ADMITTED,
            RevisionOutcome.POLICY_RESTRICTION,
            RevisionOutcome.INVALID,
            RevisionOutcome.DUPLICATE_CONFLICT,
            RevisionOutcome.STALE,
        }
        if revision_required != (self.attempted_revision_id is not None):
            raise ValueError("Outcome has inconsistent attempted revision reference.")
        if self.attempted_revision_id == before.revision_id:
            raise ValueError("An attempted revision cannot alias last valid evidence.")
        if self.outcome is RevisionOutcome.LIMIT_REACHED:
            counter = ACTION_COUNTER.get(self.action)
            if (
                counter is None
                or getattr(self.before.counters, counter)
                != COUNTER_LIMITS[COUNTER_NAMES.index(counter)]
            ):
                raise ValueError(
                    "Limit rejection requires an exhausted response counter."
                )
        mutates = self.outcome in {
            RevisionOutcome.ADMITTED,
            RevisionOutcome.POLICY_RESTRICTION,
        }
        if not mutates:
            if self.before != self.after or self.context_after_event_id is not None:
                raise ValueError("Rejected admission cannot mutate claim or context.")
            if self.allowance is not None:
                raise ValueError("Rejected admission has no allowance assessment.")
            return
        if self.context_before_event_id is None:
            raise ValueError("Mutation requires authoritative before-context.")
        if self.context_after_event_id != self.operation_id:
            raise ValueError("Mutation context must belong to the operation event.")
        if after.state_version != before.state_version + 1:
            raise ValueError("Mutation must advance state exactly once.")
        _validate_allowance_value(self.allowance)
        deltas = tuple(
            getattr(self.after.counters, name) - getattr(self.before.counters, name)
            for name in COUNTER_NAMES
        )
        if self.outcome is RevisionOutcome.POLICY_RESTRICTION:
            if (
                after.evidence_version != before.evidence_version
                or after.revision_id != before.revision_id
                or after.status != "POLICY_RESTRICTION"
                or self.after.reason_code != "REVISION_ALLOWANCE_EXCEEDED"
                or self.after.question_event_id is not None
                or any(deltas)
                or self.allowance.outcome is not AllowanceOutcome.EXCEEDS_ALLOWANCE
            ):
                raise ValueError("Invalid allowance restriction result.")
        else:
            counter = ACTION_COUNTER.get(self.action)
            expected_deltas = tuple(int(name == counter) for name in COUNTER_NAMES)
            if (
                after.evidence_version != before.evidence_version + 1
                or after.revision_id != self.attempted_revision_id
                or after.revision_id == before.revision_id
                or after.status != before.status
                or deltas != expected_deltas
                or self.allowance.outcome is AllowanceOutcome.EXCEEDS_ALLOWANCE
            ):
                raise ValueError("Invalid accepted revision result.")
            if self.action is not RevisionAction.ORDINARY_CORRECTION:
                if (
                    self.after.reason_code != PENDING_EVALUATION_REASON
                    or self.after.question_event_id is not None
                ):
                    raise ValueError("Accepted response must await evaluation.")
            elif self.after.reason_code not in (
                self.before.reason_code,
                PENDING_EVALUATION_REASON,
            ):
                raise ValueError("Ordinary admission has an invalid resulting reason.")
            elif self.after.question_event_id != (
                None
                if self.after.reason_code == PENDING_EVALUATION_REASON
                else self.before.question_event_id
            ):
                raise ValueError("Ordinary admission has an invalid question pointer.")

    @property
    def claim_id(self) -> str:
        return self.before.anchor.claim_id

    @property
    def event_id(self) -> str:
        return self.operation_id


def admit_claim_revision(
    connection: sqlite3.Connection,
    *,
    operation_id: str,
    claim_id: str,
    action: RevisionAction,
    expected_status: str | None,
    expected_evidence_version: int,
    expected_state_version: int,
    context_event_id: str,
    raw_input: dict[str, object],
    occurred_at: datetime,
    resolves_inability_operation_id: str | None = None,
) -> RevisionAdmissionResult:
    """Admit or replay a correction/response in caller-owned BEGIN IMMEDIATE.

    Use connect_database(), standard text decoding and write_transaction(). Keep
    input stable through capture/preparation. Returned writes are provisional
    until commit and never authorize semantic execution. Counted responses require
    an applicable open obligation and an available opportunity. Equivalent retries
    return the immutable original result with replayed=True, without current-state
    checks, financial reassessment or writes. Replayed history grants no present
    execution authority.

    resolves_inability_operation_id explicitly confirms that this ordinary
    correction resolves the exact active component inability report, even with
    unchanged values. It is durable request identity, not execution permission.
    """
    # Context imports these value contracts. Import execution only on invocation
    # so existing imports of either public module remain independent.
    from expense_approval._revision_admission_store import _admit_fresh_revision

    return _admit_fresh_revision(
        connection,
        operation_id=operation_id,
        claim_id=claim_id,
        action=action,
        expected_status=expected_status,
        expected_evidence_version=expected_evidence_version,
        expected_state_version=expected_state_version,
        context_event_id=context_event_id,
        raw_input=raw_input,
        occurred_at=occurred_at,
        resolves_inability_operation_id=resolves_inability_operation_id,
    )
