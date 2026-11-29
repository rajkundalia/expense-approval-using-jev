"""Focused values and J1 policy contracts; no database or provider fixtures."""

import json
import sqlite3
from dataclasses import FrozenInstanceError, fields, replace
from fractions import Fraction
from itertools import product

import pytest

from expense_approval import decision_policy as policy
from expense_approval import semantic_requests as requests
from expense_approval import semantic_responses as responses
from expense_approval import settings
from expense_approval.claim_input import ReimbursementCategory

Action = policy.PolicyAction
Reason = policy.PolicyReason
COUNTERS = (
    ("uncertain_item_corrections", 1),
    ("reliable_item_corrections", 1),
    ("category_corrections", 2),
    ("semantic_responses", 2),
)
APPROVED = {
    Reason.J1_UNRELIABLE: Action.REQUEST_ITEM_NAME_CORRECTION,
    Reason.J1_UNCERTAIN_LIMIT_REACHED: Action.REFER_TO_BENEFITS,
    Reason.J1_MATCHING_COVERED_CATEGORY: Action.CONTINUE_TO_J2,
    Reason.J1_CATEGORY_MISMATCH: Action.REQUEST_CATEGORY_CORRECTION,
    Reason.J1_CATEGORY_LIMIT_REACHED: Action.REFER_TO_BENEFITS,
    Reason.J1_OTHER: Action.RECOMMEND_POLICY_RESTRICTION,
    Reason.J1_INSUFFICIENT_INFORMATION: Action.REQUEST_ITEM_NAME_CORRECTION,
    Reason.J1_MIXED_ITEMS: Action.REQUEST_SINGLE_ITEM_CORRECTION,
    Reason.J1_RELIABLE_ITEM_LIMIT_REACHED: Action.REFER_TO_BENEFITS,
    Reason.J2_SUPPORTED: Action.CONTINUE_TO_FINAL_CHECKS,
    Reason.J2_UNRELATED: Action.RECOMMEND_POLICY_RESTRICTION,
    Reason.J2_INCONSISTENT: Action.REFER_TO_BENEFITS,
    Reason.J2_UNCLEAR: Action.REQUEST_PURPOSE_CLARIFICATION,
    Reason.J2_SEMANTIC_LIMIT_REACHED: Action.REFER_TO_BENEFITS,
    Reason.J2_UNRELIABLE: Action.REQUEST_PURPOSE_CLARIFICATION,
}


def make_result(
    label="WELLNESS",
    *,
    category=ReimbursementCategory.WELLNESS,
    confidence=0.70,
    winning=0.65,
    runner_up=0.35,
    minimum_margin=Fraction(3, 10),
    kind="J1",
    status=None,
):
    anchor = requests.EvidenceAnchor(
        "claim-sensitive", "revision-sensitive", 1, status, 1
    )
    is_j1 = kind == "J1"
    request = requests.ConstructedRequest(
        anchor=anchor,
        selected_category=category,
        question_kind=kind,
        question_revision="j1-category-v1" if is_j1 else "j2-purpose-v1",
        model_version="typesafe/jev-1.14-20261014",
        question_name="category" if is_j1 else "purpose_alignment",
        instructions=(
            requests._J1_INSTRUCTIONS if is_j1 else requests._j2_instructions(category)
        ),
        state=(
            (("invoice_item_name", "item-sensitive"),)
            if is_j1
            else (
                ("invoice_item_name", "item-sensitive"),
                ("policy_category", category.value),
                ("employee_justification", "purpose-sensitive"),
            )
        ),
        criteria=requests._J1_CRITERIA if is_j1 else requests._J2_CRITERIA,
    )
    probabilities = dict.fromkeys(dict(request.criteria), 0)
    probabilities[label] = winning
    other = next(candidate for candidate in probabilities if candidate != label)
    probabilities[other] = runner_up
    body = {
        "model": request.model_version,
        "answers": {
            request.question_name: {
                "type": "choice",
                "choice": label,
                "confidence": confidence,
                "probabilities": probabilities,
            }
        },
    }
    return responses.InterpretedChoice(
        request, json.dumps(body), Fraction(7, 10), minimum_margin
    )


def make_context(result, **changes):
    values = {name: 0 for name, _ in COUNTERS}
    values.update(changes)
    return policy.DecisionContext(result.request.anchor, **values)


def assert_recommendation(result, context, reason):
    recommendation = policy.recommend_j1(result=result, context=context)
    assert recommendation == policy.PolicyRecommendation(APPROVED[reason], reason)
    return recommendation


def test_complete_shared_vocabulary_and_no_j2_implementation():
    assert set(Reason) == set(APPROVED)
    assert set(Action) == set(APPROVED.values())
    assert all(member.value == member.name for member in (*Action, *Reason))
    assert not hasattr(policy, "recommend_j2")


@pytest.mark.parametrize("action,reason", list(product(Action, Reason)))
def test_every_recommendation_pair(action, reason):
    if APPROVED[reason] is action:
        assert policy.PolicyRecommendation(action, reason).action is action
    else:
        with pytest.raises(
            ValueError, match="^Action and reason must be an approved pair.$"
        ):
            policy.PolicyRecommendation(action, reason)


@pytest.mark.parametrize("action,reason", [(None, None), ("secret", None)])
def test_action_type_precedes_reason_type(action, reason):
    with pytest.raises(TypeError, match="^Action must be a PolicyAction.$"):
        policy.PolicyRecommendation(action, reason)


def test_reason_type_and_replacement_revalidate_pairs():
    with pytest.raises(TypeError, match="^Reason must be a PolicyReason.$"):
        policy.PolicyRecommendation(Action.CONTINUE_TO_J2, "secret")
    original = policy.PolicyRecommendation(
        Action.CONTINUE_TO_J2, Reason.J1_MATCHING_COVERED_CATEGORY
    )
    with pytest.raises(ValueError):
        replace(original, reason=Reason.J2_SUPPORTED)
    changed = replace(
        original, action=Action.CONTINUE_TO_FINAL_CHECKS, reason=Reason.J2_SUPPORTED
    )
    assert original.action is Action.CONTINUE_TO_J2
    assert changed.action is Action.CONTINUE_TO_FINAL_CHECKS


@pytest.mark.parametrize("name,maximum", COUNTERS)
def test_counter_domain_boundaries_and_replacement(name, maximum):
    original = make_context(make_result())
    for valid in range(maximum + 1):
        assert getattr(replace(original, **{name: valid}), name) == valid
    for invalid in (-1, maximum + 1):
        with pytest.raises(ValueError, match=rf"^{name} must be within"):
            replace(original, **{name: invalid})
    assert getattr(original, name) == 0


class IntegerSubclass(int):
    pass


@pytest.mark.parametrize("name,maximum", COUNTERS)
@pytest.mark.parametrize(
    "invalid", [False, True, 0.0, "secret", None, IntegerSubclass(0)]
)
def test_exact_counter_types(name, maximum, invalid):
    with pytest.raises(TypeError, match=rf"^{name} must be a built-in integer.$"):
        make_context(make_result(), **{name: invalid})


def test_context_anchor_type_then_complete_field_precedence():
    with pytest.raises(TypeError, match="^Anchor must be an EvidenceAnchor.$"):
        policy.DecisionContext(None, "secret", -1, -1, -1)
    original = make_context(make_result())
    for index, (name, maximum) in enumerate(COUNTERS):
        changes = {later: None for later, _ in COUNTERS[index + 1 :]}
        changes[name] = maximum + 1
        with pytest.raises(ValueError, match=rf"^{name} must be within"):
            replace(original, **changes)
        changes[name] = "secret"
        with pytest.raises(TypeError, match=rf"^{name} must be a built-in integer.$"):
            replace(original, **changes)


def test_context_requires_all_counts_and_exact_anchor_type():
    result = make_result()
    with pytest.raises(TypeError):
        policy.DecisionContext(result.request.anchor)
    anchor_subclass = type("AnchorSubclass", (requests.EvidenceAnchor,), {})
    anchor = anchor_subclass("claim", "revision", 1, None, 1)
    with pytest.raises(TypeError, match="^Anchor must be an EvidenceAnchor.$"):
        policy.DecisionContext(anchor, 0, 0, 0, 0)


@pytest.mark.parametrize("category", list(ReimbursementCategory))
@pytest.mark.parametrize("exhausted", [False, True])
def test_all_covered_matching_categories_continue_even_when_exhausted(
    category, exhausted
):
    result = make_result(category.value, category=category)
    counts = {name: maximum if exhausted else 0 for name, maximum in COUNTERS}
    assert_recommendation(
        result, make_context(result, **counts), Reason.J1_MATCHING_COVERED_CATEGORY
    )


@pytest.mark.parametrize(
    "label", [category.value for category in ReimbursementCategory]
)
@pytest.mark.parametrize("count", [0, 1, 2])
def test_covered_mismatch_uses_only_category_counter(label, count):
    selected = (
        ReimbursementCategory.SMARTPHONE
        if label == "WELLNESS"
        else ReimbursementCategory.WELLNESS
    )
    result = make_result(label, category=selected)
    context = make_context(
        result,
        category_corrections=count,
        uncertain_item_corrections=1,
        reliable_item_corrections=1,
        semantic_responses=2,
    )
    reason = (
        Reason.J1_CATEGORY_LIMIT_REACHED if count == 2 else Reason.J1_CATEGORY_MISMATCH
    )
    assert_recommendation(result, context, reason)


@pytest.mark.parametrize(
    "label",
    [category.value for category in ReimbursementCategory]
    + ["OTHER", "INSUFFICIENT_INFORMATION", "MIXED_ITEMS"],
)
@pytest.mark.parametrize("failure", ["confidence", "margin", "both"])
@pytest.mark.parametrize("count", [0, 1])
def test_reliability_gates_every_label_before_category_or_other_limits(
    label, failure, count
):
    result = make_result(
        label,
        confidence=0.69 if failure in ("confidence", "both") else 0.70,
        winning=0.645 if failure in ("margin", "both") else 0.65,
        runner_up=0.355 if failure in ("margin", "both") else 0.35,
    )
    context = make_context(
        result,
        uncertain_item_corrections=count,
        reliable_item_corrections=1,
        category_corrections=2,
        semantic_responses=2,
    )
    reason = Reason.J1_UNCERTAIN_LIMIT_REACHED if count else Reason.J1_UNRELIABLE
    assert_recommendation(result, context, reason)


@pytest.mark.parametrize("label", ["INSUFFICIENT_INFORMATION", "MIXED_ITEMS"])
@pytest.mark.parametrize("count", [0, 1])
def test_reliable_unresolved_labels_share_one_limit(label, count):
    result = make_result(label)
    context = make_context(
        result,
        reliable_item_corrections=count,
        uncertain_item_corrections=1,
        category_corrections=2,
        semantic_responses=2,
    )
    reason = (
        Reason.J1_RELIABLE_ITEM_LIMIT_REACHED
        if count
        else Reason.J1_INSUFFICIENT_INFORMATION
        if label == "INSUFFICIENT_INFORMATION"
        else Reason.J1_MIXED_ITEMS
    )
    assert_recommendation(result, context, reason)


def test_other_and_exact_inclusive_reliability_boundaries():
    result = make_result("OTHER")
    assert result.reliability.confidence_passes and result.reliability.margin_passes
    assert_recommendation(
        result,
        make_context(result, **{name: maximum for name, maximum in COUNTERS}),
        Reason.J1_OTHER,
    )
    stricter = replace(result, min_probability_margin=Fraction("0.30000000000000004"))
    assert_recommendation(stricter, make_context(stricter), Reason.J1_UNRELIABLE)


def test_zero_margin_threshold_permits_a_tie_without_policy_recalculation():
    result = make_result(winning=0.5, runner_up=0.5, minimum_margin=Fraction(0))
    assert result.reliability.margin == 0
    assert_recommendation(
        result, make_context(result), Reason.J1_MATCHING_COVERED_CATEGORY
    )


@pytest.mark.parametrize(
    "status",
    [
        None,
        "NEED_INFO",
        "HUMAN_REVIEW",
        "POLICY_RESTRICTION",
        "CANCELLED",
        "PROCESSABLE",
    ],
)
def test_all_anchor_statuses_remain_offline_assessable(status):
    result = make_result(status=status)
    assert_recommendation(
        result, make_context(result), Reason.J1_MATCHING_COVERED_CATEGORY
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("claim_id", "other-sensitive"),
        ("revision_id", "other-sensitive"),
        ("evidence_version", 2),
        ("state_version", 2),
        ("status", "NEED_INFO"),
    ],
)
def test_every_anchor_coordinate_must_match(field, value):
    result = make_result()
    context = replace(
        make_context(result), anchor=replace(result.request.anchor, **{field: value})
    )
    with pytest.raises(
        ValueError, match="^Context anchor must match the result anchor.$"
    ):
        policy.recommend_j1(result=result, context=context)


def test_anchor_equality_is_by_value_without_a_provenance_claim():
    result = make_result()
    context = replace(make_context(result), anchor=replace(result.request.anchor))
    assert context.anchor is not result.request.anchor
    assert_recommendation(result, context, Reason.J1_MATCHING_COVERED_CATEGORY)


def test_public_validation_precedence_and_no_technical_failure_translation():
    for invalid in (
        None,
        {},
        "secret",
        responses.ResponseInterpretationError(
            kind="MISSING", reason="MISSING_RESPONSE"
        ),
    ):
        with pytest.raises(TypeError, match="^Result must be an InterpretedChoice.$"):
            policy.recommend_j1(result=invalid, context=None)
    j2 = make_result("SUPPORTED", kind="J2")
    with pytest.raises(TypeError, match="^Context must be a DecisionContext.$"):
        policy.recommend_j1(result=j2, context=None)
    mismatch = replace(
        make_context(j2), anchor=replace(j2.request.anchor, state_version=2)
    )
    with pytest.raises(ValueError, match="^Result must have question kind J1.$"):
        policy.recommend_j1(result=j2, context=mismatch)


def test_public_exact_types_reject_normally_initialized_subclasses():
    result = make_result()
    context = make_context(result)
    for value, argument, message in (
        (result, "result", "Result must be an InterpretedChoice."),
        (context, "context", "Context must be a DecisionContext."),
    ):
        subclass = type("ValueSubclass", (type(value),), {})
        parameters = {
            field.name: getattr(value, field.name)
            for field in fields(value)
            if field.init
        }
        replacement = subclass(**parameters)
        arguments = {"result": result, "context": context, argument: replacement}
        with pytest.raises(TypeError) as caught:
            policy.recommend_j1(**arguments)
        assert str(caught.value) == message


def test_immutability_minimal_fields_and_no_inability_input():
    result = make_result()
    context = make_context(result)
    recommendation = policy.recommend_j1(result=result, context=context)
    assert tuple(field.name for field in fields(context)) == (
        "anchor",
        *(name for name, _ in COUNTERS),
    )
    assert tuple(field.name for field in fields(recommendation)) == ("action", "reason")
    for value, name, replacement in (
        (context, "semantic_responses", 1),
        (recommendation, "action", Action.REFER_TO_BENEFITS),
    ):
        assert not hasattr(value, "__dict__")
        with pytest.raises(FrozenInstanceError):
            setattr(value, name, replacement)
        assert "sensitive" not in repr(value)
    with pytest.raises(TypeError):
        policy.recommend_j1(
            result=result, context=context, component_unidentifiable=True
        )


def test_repeated_recommendations_do_not_reparse_or_access_external_dependencies(
    monkeypatch,
):
    result = make_result("MIXED_ITEMS")
    context = make_context(result)
    original_text = result.response_json

    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected external dependency or reinterpretation")

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", forbidden)
        patch.setattr(sqlite3, "connect", forbidden)
        patch.setattr(settings, "load_settings", forbidden)
        patch.setattr(responses, "_validate_response", forbidden)
        for _ in range(3):
            assert_recommendation(result, context, Reason.J1_MIXED_ITEMS)
    assert result.response_json == original_text
    assert context.reliable_item_corrections == 0
    assert context.anchor is result.request.anchor
