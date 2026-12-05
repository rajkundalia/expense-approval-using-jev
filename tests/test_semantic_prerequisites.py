"""Immutable prerequisite values preserve F5 retention and J2 outcome mapping."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from fractions import Fraction

import pytest
from test_decision_policy import make_result
from test_revision_context import open_context

from expense_approval import semantic_prerequisites as public
from expense_approval.allowance_policy import assess_allowance
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.historical_j1 import (
    J1EvidenceReference,
    J1HistoryOutcome,
    J1HistoryReason,
    J1HistoryResolution,
)
from expense_approval.revision_admission import RevisionCounters
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_prerequisites import (
    PrerequisiteAdmissionReference as Admission,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteContextReference as Context,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteMode as Mode,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome as Outcome,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteReason as Reason,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteRetryReference as Retry,
)
from expense_approval.semantic_prerequisites import (
    SemanticPrerequisiteAssessment as Assessment,
)
from expense_approval.semantic_requests import EvidenceAnchor

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
TARGET = EvidenceAnchor("claim", "revision", 1, None, 1)
ADMISSION = Admission(
    "admission",
    "INITIAL_ADMISSION",
    TARGET,
    NOW,
    date(2026, 10, 31),
    RevisionCounters(0, 0, 0, 0),
)


def allowance(exceeds=False):
    return assess_allowance(
        ReimbursementCategory.WELLNESS,
        date(2026, 10, 1),
        Decimal("1000"),
        Decimal("30000") if exceeds else Decimal("0"),
    )


def history(reason=J1HistoryReason.RELIABLE_CATEGORY_MATCH):
    kwargs = {}
    if reason in (J1HistoryReason.RELIABLE_CATEGORY_MATCH, J1HistoryReason.UNRELIABLE):
        result = make_result(
            confidence=0.69 if reason is J1HistoryReason.UNRELIABLE else 0.7
        )
        result = replace(result, request=replace(result.request, anchor=TARGET))
        kwargs = dict(
            interpreted_result=result,
            historically_applicable=True,
            reuse_eligible=result.reliability.reliable,
            satisfies_j2_prerequisite=result.reliability.reliable,
        )
    return J1HistoryResolution(
        target_anchor=TARGET,
        min_confidence=Fraction(7, 10),
        min_probability_margin=Fraction(3, 10),
        outcome=J1HistoryOutcome.RESOLVED
        if kwargs
        else J1HistoryOutcome.UNSUPPORTED_EVIDENCE
        if reason is J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED
        else J1HistoryOutcome.NO_APPLICABLE_RESULT,
        reason_code=reason,
        selected_evaluation_id="evaluation",
        source_anchor=TARGET,
        evidence_interval=(
            J1EvidenceReference(TARGET.claim_id, TARGET.revision_id, 1),
        ),
        **kwargs,
    )


def assessment(reason=Reason.FRESH_PREREQUISITES_MET, **overrides):
    unsupported = reason in public._UNSUPPORTED
    eligible = reason in public._ELIGIBLE
    retry_mode = reason in public._RETRY_REASONS
    values = dict(
        target_anchor=TARGET,
        question_kind="J1",
        mode=Mode.TECHNICAL_RETRY if retry_mode else Mode.FRESH,
        min_confidence=Fraction(7, 10),
        min_probability_margin=Fraction(3, 10),
        outcome=Outcome.ELIGIBLE
        if eligible
        else Outcome.UNSUPPORTED_EVIDENCE
        if unsupported
        else Outcome.INELIGIBLE,
        reason_code=reason,
        retry_evaluation_id="retry" if retry_mode else None,
        examined_admission_event_ids=("admission",),
        admission=ADMISSION,
    )
    if eligible:
        values["request"] = replace(make_result().request, anchor=TARGET)
    if reason in public._ELIGIBLE | public._J1_STAGE | {Reason.ALLOWANCE_EXCEEDED}:
        values["allowance"] = allowance(reason is Reason.ALLOWANCE_EXCEEDED)
    if reason in public._J1_STAGE:
        values["question_kind"] = "J2"
        values["historical_j1"] = history(
            J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED
            if unsupported
            else J1HistoryReason.SELECTED_PENDING
        )
    if reason is Reason.RETRY_PREREQUISITES_MET:
        values["retry"] = Retry(
            "retry",
            TARGET,
            "J1",
            "revision",
            "model",
            NOW,
            NOW,
            None,
            "RECORDED_FAILURE",
            "TIMEOUT",
        )
    if reason is Reason.CURRENT_STATE_INELIGIBLE:
        values["target_anchor"] = replace(TARGET, status="CANCELLED", state_version=2)
    if reason in (Reason.EMPLOYEE_RESPONSE_REQUIRED, Reason.NO_EVALUATION_OBLIGATION):
        context = open_context(
            claim=TARGET.claim_id, revision=TARGET.revision_id, event="context"
        )
        if reason is Reason.NO_EVALUATION_OBLIGATION:
            context = replace(
                context,
                mode=ContextMode.NO_EMPLOYEE_ACTION,
                obligation=None,
                state=replace(context.state, reason_code="CORRECTION_AVAILABLE"),
            )
        values.update(
            target_anchor=context.state.anchor,
            context=Context("context", context),
            examined_context_event_ids=("context",),
        )
    if reason is Reason.IDENTITY_BLOCKED:
        values["blocking_claim_id"] = "other"
    if reason in (Reason.ADMISSION_UNPROVEN, Reason.ADMISSION_FORMAT_UNSUPPORTED):
        values["admission"] = None
    values.update(overrides)
    return Assessment(**values)


@pytest.mark.parametrize("reason", list(Reason))
def test_every_controlled_reason_has_required_retention_and_exact_outcome(reason):
    result = assessment(reason)
    assert result.reason_code is reason
    assert (result.request is not None) == (result.outcome is Outcome.ELIGIBLE)
    assert (result.historical_j1 is not None) == (reason in public._J1_STAGE)
    assert result.min_confidence == Fraction(7, 10)
    with pytest.raises(ValueError):
        replace(
            result,
            outcome=Outcome.INELIGIBLE
            if result.outcome is Outcome.ELIGIBLE
            else Outcome.ELIGIBLE,
        )


def test_values_are_frozen_slotted_and_public_assessor_remains_deferred():
    result = assessment()
    for value, field in [(result, "reason_code"), (ADMISSION, "event_id")]:
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, None)
        assert not hasattr(value, "__dict__")
    assert not hasattr(public, "assess_semantic_prerequisites")


@pytest.mark.parametrize(
    "change",
    [
        {"min_confidence": 0.7},
        {"min_probability_margin": Fraction(2)},
        {"mode": "FRESH"},
        {"reason_code": "FRESH_PREREQUISITES_MET"},
        {"target_anchor": None},
        {"question_kind": "J3"},
        {"examined_admission_event_ids": []},
        {"examined_admission_event_ids": ("admission", "admission")},
        {"admission": None},
        {"allowance": None},
        {"request": None},
        {"retry_evaluation_id": "unrequested"},
        {"blocking_claim_id": "other"},
        {"historical_j1": history()},
        {"admission": replace(ADMISSION, event_id="unexamined")},
        {
            "admission": replace(
                ADMISSION, original_after_anchor=replace(TARGET, revision_id="other")
            )
        },
    ],
)
def test_favorable_result_rejects_invalid_types_flags_and_retention(change):
    with pytest.raises((TypeError, ValueError)):
        assessment(**change)


@pytest.mark.parametrize(
    "reason",
    [
        Reason.ADMISSION_UNPROVEN,
        Reason.RETRY_NOT_TECHNICAL_FAILURE,
        Reason.ALLOWANCE_EXCEEDED,
    ],
)
def test_noneligible_result_cannot_expose_request(reason):
    with pytest.raises(ValueError):
        assessment(reason, request=replace(make_result().request, anchor=TARGET))


@pytest.mark.parametrize(
    "j1_reason,expected",
    [
        (
            J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED,
            Reason.J1_PREREQUISITE_UNSUPPORTED,
        ),
        (J1HistoryReason.SELECTED_PENDING, Reason.J1_PREREQUISITE_NOT_SATISFIED),
        (J1HistoryReason.UNRELIABLE, Reason.J1_PREREQUISITE_NOT_SATISFIED),
        (J1HistoryReason.RELIABLE_CATEGORY_MATCH, Reason.FRESH_PREREQUISITES_MET),
    ],
)
def test_j2_mapping_preserves_complete_historical_resolution(j1_reason, expected):
    retained = history(j1_reason)
    request = (
        replace(make_result("SUPPORTED", kind="J2").request, anchor=TARGET)
        if expected is Reason.FRESH_PREREQUISITES_MET
        else None
    )
    result = assessment(
        expected, question_kind="J2", historical_j1=retained, request=request
    )
    assert result.historical_j1 is retained
    for reason in (
        Reason.J1_PREREQUISITE_NOT_SATISFIED,
        Reason.J1_PREREQUISITE_UNSUPPORTED,
    ):
        if reason is not expected:
            with pytest.raises(ValueError):
                assessment(reason, question_kind="J2", historical_j1=retained)


@pytest.mark.parametrize(
    "change",
    [
        {"action": "unknown"},
        {"original_submitted_at": NOW.replace(tzinfo=None)},
        {"original_submission_date": NOW},
        {"counters": (0, 0, 0, 0)},
        {"original_after_anchor": replace(TARGET, state_version=2)},
    ],
)
def test_admission_reference_preserves_original_coordinates_and_types(change):
    with pytest.raises((TypeError, ValueError)):
        replace(ADMISSION, **change)


@pytest.mark.parametrize(
    "change",
    [
        {"completed_at": NOW.replace(tzinfo=None)},
        {"completed_at": None},
        {"failure_reason": None},
        {"failure_kind": "UNKNOWN"},
        {"write_disposition": "unknown"},
        {"question_kind": "J3"},
    ],
)
def test_retry_reference_safe_classifications_and_completion_shape(change):
    reference = Retry(
        "retry",
        TARGET,
        "J1",
        "revision",
        "model",
        NOW,
        NOW,
        None,
        "RECORDED_FAILURE",
        "TIMEOUT",
    )
    with pytest.raises((TypeError, ValueError)):
        replace(reference, **change)


@pytest.mark.parametrize(
    "reason",
    [
        Reason.FRESH_PREREQUISITES_MET,
        Reason.IDENTITY_BLOCKED,
        Reason.ALLOWANCE_EXCEEDED,
    ],
)
def test_s1_f3_fresh_financial_stages_reject_no_employee_action(reason):
    context = open_context(
        claim=TARGET.claim_id, revision=TARGET.revision_id, event="context"
    )
    context = replace(
        context,
        mode=ContextMode.NO_EMPLOYEE_ACTION,
        obligation=None,
        state=replace(context.state, reason_code="TECHNICAL_FAILURE"),
    )
    changes = dict(
        target_anchor=context.state.anchor,
        context=Context("context", context),
        examined_context_event_ids=("context",),
    )
    if reason is Reason.FRESH_PREREQUISITES_MET:
        changes["request"] = replace(make_result().request, anchor=context.state.anchor)
    with pytest.raises(ValueError):
        assessment(reason, **changes)


def test_s1_f3_technical_retry_can_retain_no_employee_action():
    context = open_context(
        claim=TARGET.claim_id, revision=TARGET.revision_id, event="context"
    )
    context = replace(
        context,
        mode=ContextMode.NO_EMPLOYEE_ACTION,
        obligation=None,
        state=replace(context.state, reason_code="TECHNICAL_FAILURE"),
    )
    result = assessment(
        Reason.RETRY_PREREQUISITES_MET,
        target_anchor=context.state.anchor,
        context=Context("context", context),
        examined_context_event_ids=("context",),
        request=replace(make_result().request, anchor=context.state.anchor),
    )
    assert result.mode is Mode.TECHNICAL_RETRY
