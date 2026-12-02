"""Local revision result invariants, without exercising admission execution."""

from dataclasses import FrozenInstanceError, replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from expense_approval.allowance_policy import assess_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.initial_admission import ValidationIssue
from expense_approval.revision_admission import (
    ACTION_COUNTER,
    COUNTER_LIMITS,
    COUNTER_NAMES,
    PENDING_EVALUATION_REASON,
    RevisionAction,
    RevisionAdmissionResult,
    RevisionCounters,
    RevisionOutcome,
    RevisionReason,
    RevisionState,
)
from expense_approval.semantic_requests import EvidenceAnchor


def state(**changes):
    value = RevisionState(
        EvidenceAnchor("claim", "revision", 1, "NEED_INFO", 2),
        "FIELD_CORRECTION",
        RevisionCounters(0, 0, 0, 0),
        None,
    )
    return replace(value, **changes)


def recorded(
    outcome=RevisionOutcome.INVALID, action=RevisionAction.ORDINARY_CORRECTION
):
    before = state()
    reasons = {
        RevisionOutcome.INVALID: RevisionReason.INVALID_FIELDS,
        RevisionOutcome.DUPLICATE_CONFLICT: RevisionReason.IDENTITY_ALREADY_OWNED,
        RevisionOutcome.STALE: RevisionReason.EXPECTED_STATE_MISMATCH,
        RevisionOutcome.NOT_EDITABLE: RevisionReason.STATE_NOT_EDITABLE,
        RevisionOutcome.ACTION_NOT_ALLOWED: RevisionReason.CONTEXT_UNAVAILABLE,
        RevisionOutcome.LIMIT_REACHED: RevisionReason.RESPONSE_OPPORTUNITY_EXHAUSTED,
        RevisionOutcome.ADMITTED: RevisionReason.REVISION_ADMISSION_PASSED,
        RevisionOutcome.POLICY_RESTRICTION: RevisionReason.REVISION_ALLOWANCE_EXCEEDED,
    }
    if outcome is RevisionOutcome.NOT_EDITABLE:
        before = replace(before, anchor=replace(before.anchor, status="CANCELLED"))
    if outcome is RevisionOutcome.LIMIT_REACHED:
        action = RevisionAction.SEMANTIC_RESPONSE
        before = replace(before, counters=RevisionCounters(0, 0, 0, 2))
    after = before
    operation = str(uuid4())
    context_after = None
    allowance = None
    if outcome in (RevisionOutcome.ADMITTED, RevisionOutcome.POLICY_RESTRICTION):
        restricted = outcome is RevisionOutcome.POLICY_RESTRICTION
        counters = before.counters
        if action in ACTION_COUNTER and not restricted:
            counters = replace(counters, **{ACTION_COUNTER[action]: 1})
        after = replace(
            before,
            anchor=replace(
                before.anchor,
                revision_id="revision" if restricted else "attempt",
                evidence_version=1 if restricted else 2,
                state_version=3,
                status="POLICY_RESTRICTION" if restricted else "NEED_INFO",
            ),
            reason_code="REVISION_ALLOWANCE_EXCEEDED"
            if restricted
            else PENDING_EVALUATION_REASON,
            counters=counters,
        )
        context_after = operation
        allowance = assess_allowance(
            ReimbursementCategory.BUSINESS_HOTEL
            if not restricted
            else ReimbursementCategory.WELLNESS,
            date(2026, 10, 1),
            Decimal("40000" if restricted else "10"),
            Decimal("0") if restricted else None,
        )
    event_only = outcome in {
        RevisionOutcome.NOT_EDITABLE,
        RevisionOutcome.ACTION_NOT_ALLOWED,
        RevisionOutcome.LIMIT_REACHED,
    }
    return RevisionAdmissionResult(
        operation,
        action,
        outcome,
        reasons[outcome],
        before,
        after,
        replace(before.anchor, state_version=1)
        if outcome is RevisionOutcome.STALE
        else before.anchor,
        None if event_only else "attempt",
        "context",
        context_after,
        allowance,
        (
            ValidationIssue(
                ("invoice_date",), "invalid_field", "Enter an eligible date."
            ),
        )
        if outcome is RevisionOutcome.INVALID
        else (),
    )


@pytest.mark.parametrize("outcome", list(RevisionOutcome))
def test_outcome_record_shapes_and_historical_values(outcome):
    value = recorded(outcome)
    assert value.claim_id == "claim"
    assert value.event_id == value.operation_id
    assert replace(value, replayed=True).before == value.before
    assert not hasattr(value, "can_execute")
    assert "claim" not in repr(value)
    with pytest.raises(FrozenInstanceError):
        value.replayed = True


@pytest.mark.parametrize("action", list(RevisionAction))
def test_accepted_action_increments_only_its_own_counter(action):
    value = recorded(RevisionOutcome.ADMITTED, action)
    for name in COUNTER_NAMES:
        assert getattr(value.after.counters, name) == int(
            ACTION_COUNTER.get(action) == name
        )
    with pytest.raises(ValueError):
        replace(
            value, after=replace(value.after, counters=RevisionCounters(1, 1, 2, 2))
        )


@pytest.mark.parametrize("action", list(RevisionAction))
def test_allowance_failure_preserves_evidence_and_every_counter(action):
    value = recorded(RevisionOutcome.POLICY_RESTRICTION, action)
    assert value.before.anchor.revision_id == value.after.anchor.revision_id
    assert value.before.counters == value.after.counters
    with pytest.raises(ValueError):
        replace(
            value,
            after=replace(
                value.after, anchor=replace(value.after.anchor, revision_id="attempt")
            ),
        )


@pytest.mark.parametrize(
    "name,maximum", list(zip(COUNTER_NAMES, COUNTER_LIMITS, strict=True))
)
@pytest.mark.parametrize("bad", [True, 1.0, "1", -1, 3])
def test_counter_types_and_bounds(name, maximum, bad):
    with pytest.raises((TypeError, ValueError)):
        replace(RevisionCounters(0, 0, 0, 0), **{name: bad})
    assert (
        getattr(replace(RevisionCounters(0, 0, 0, 0), **{name: maximum}), name)
        == maximum
    )


@pytest.mark.parametrize(
    "field,bad",
    [
        ("operation_id", "not-a-uuid"),
        ("action", "ORDINARY_CORRECTION"),
        ("outcome", "INVALID"),
        ("reason_code", RevisionReason.REVISION_ADMISSION_PASSED),
        ("replayed", 1),
        ("validation_issues", []),
        ("attempted_revision_id", None),
    ],
)
def test_replacement_revalidates_result(field, bad):
    with pytest.raises((TypeError, ValueError)):
        replace(recorded(), **{field: bad})


def test_rejections_cannot_mutate_or_claim_fresh_financial_assessment():
    value = recorded()
    with pytest.raises(ValueError):
        replace(value, after=replace(value.before, reason_code="changed"))
    with pytest.raises(ValueError):
        replace(value, context_after_event_id=value.operation_id)
    with pytest.raises(ValueError):
        replace(value, allowance=recorded(RevisionOutcome.ADMITTED).allowance)


def test_stale_precedence_and_noneditable_relationships():
    stale = recorded(RevisionOutcome.STALE)
    with pytest.raises(ValueError):
        replace(stale, expected_anchor=stale.before.anchor)
    invalid = recorded()
    with pytest.raises(ValueError):
        replace(
            invalid,
            expected_anchor=replace(invalid.expected_anchor, evidence_version=2),
        )
    terminal = recorded(RevisionOutcome.NOT_EDITABLE)
    with pytest.raises(ValueError):
        replace(terminal, before=state(), after=state(), expected_anchor=state().anchor)


@pytest.mark.parametrize("action", list(ACTION_COUNTER))
def test_acceptance_at_last_opportunity_preserves_other_exhausted_history(action):
    value = recorded(RevisionOutcome.ADMITTED, action)
    name = ACTION_COUNTER[action]
    after_counts = RevisionCounters(1, 1, 2, 2)
    before_counts = replace(after_counts, **{name: getattr(after_counts, name) - 1})
    accepted = replace(
        value,
        before=replace(value.before, counters=before_counts),
        after=replace(value.after, counters=after_counts),
    )
    assert accepted.after.counters == after_counts


def test_limit_rejection_cannot_be_used_for_an_unexhausted_or_ordinary_action():
    value = recorded(RevisionOutcome.LIMIT_REACHED)
    with pytest.raises(ValueError):
        replace(value, action=RevisionAction.ORDINARY_CORRECTION)
    before = replace(value.before, counters=RevisionCounters(0, 0, 0, 1))
    with pytest.raises(ValueError):
        replace(value, before=before, after=before)


def test_mutation_requires_one_state_increment_and_its_own_context_event():
    value = recorded(RevisionOutcome.ADMITTED)
    with pytest.raises(ValueError):
        replace(value, context_after_event_id="other")
    with pytest.raises(ValueError):
        replace(value, context_before_event_id=None)
    with pytest.raises(ValueError):
        replace(
            value,
            after=replace(
                value.after, anchor=replace(value.after.anchor, state_version=4)
            ),
        )
