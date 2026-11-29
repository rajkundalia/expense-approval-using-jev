"""Offline recommendations only; no admission, execution or outcome authority.

Callers supply applicable evidence and recorded counter history. An applicable
explicit employee report that an eligible component or its actual amount cannot
be identified requires a separate Benefits Team referral: bypass this policy.
Missing data or a MIXED_ITEMS label alone does not establish that inability.
This module receives no inability fact and cannot enforce the caller precondition.
"""

from dataclasses import dataclass
from enum import StrEnum

from expense_approval.semantic_requests import EvidenceAnchor
from expense_approval.semantic_responses import InterpretedChoice


class PolicyAction(StrEnum):
    """Recommended handoffs, never persisted statuses or execution permissions."""

    REQUEST_ITEM_NAME_CORRECTION = "REQUEST_ITEM_NAME_CORRECTION"
    REQUEST_CATEGORY_CORRECTION = "REQUEST_CATEGORY_CORRECTION"
    REQUEST_SINGLE_ITEM_CORRECTION = "REQUEST_SINGLE_ITEM_CORRECTION"
    REQUEST_PURPOSE_CLARIFICATION = "REQUEST_PURPOSE_CLARIFICATION"
    REFER_TO_BENEFITS = "REFER_TO_BENEFITS"
    RECOMMEND_POLICY_RESTRICTION = "RECOMMEND_POLICY_RESTRICTION"
    CONTINUE_TO_J2 = "CONTINUE_TO_J2"
    CONTINUE_TO_FINAL_CHECKS = "CONTINUE_TO_FINAL_CHECKS"


class PolicyReason(StrEnum):
    """Controlled explanations shared by the J1 and future J2 policy."""

    J1_UNRELIABLE = "J1_UNRELIABLE"
    J1_UNCERTAIN_LIMIT_REACHED = "J1_UNCERTAIN_LIMIT_REACHED"
    J1_MATCHING_COVERED_CATEGORY = "J1_MATCHING_COVERED_CATEGORY"
    J1_CATEGORY_MISMATCH = "J1_CATEGORY_MISMATCH"
    J1_CATEGORY_LIMIT_REACHED = "J1_CATEGORY_LIMIT_REACHED"
    J1_OTHER = "J1_OTHER"
    J1_INSUFFICIENT_INFORMATION = "J1_INSUFFICIENT_INFORMATION"
    J1_MIXED_ITEMS = "J1_MIXED_ITEMS"
    J1_RELIABLE_ITEM_LIMIT_REACHED = "J1_RELIABLE_ITEM_LIMIT_REACHED"
    J2_SUPPORTED = "J2_SUPPORTED"
    J2_UNRELATED = "J2_UNRELATED"
    J2_INCONSISTENT = "J2_INCONSISTENT"
    J2_UNCLEAR = "J2_UNCLEAR"
    J2_SEMANTIC_LIMIT_REACHED = "J2_SEMANTIC_LIMIT_REACHED"
    J2_UNRELIABLE = "J2_UNRELIABLE"


_APPROVED_PAIRS = frozenset(
    {
        (PolicyAction.REQUEST_ITEM_NAME_CORRECTION, PolicyReason.J1_UNRELIABLE),
        (PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_UNCERTAIN_LIMIT_REACHED),
        (PolicyAction.CONTINUE_TO_J2, PolicyReason.J1_MATCHING_COVERED_CATEGORY),
        (PolicyAction.REQUEST_CATEGORY_CORRECTION, PolicyReason.J1_CATEGORY_MISMATCH),
        (PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_CATEGORY_LIMIT_REACHED),
        (PolicyAction.RECOMMEND_POLICY_RESTRICTION, PolicyReason.J1_OTHER),
        (
            PolicyAction.REQUEST_ITEM_NAME_CORRECTION,
            PolicyReason.J1_INSUFFICIENT_INFORMATION,
        ),
        (PolicyAction.REQUEST_SINGLE_ITEM_CORRECTION, PolicyReason.J1_MIXED_ITEMS),
        (PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_RELIABLE_ITEM_LIMIT_REACHED),
        (PolicyAction.CONTINUE_TO_FINAL_CHECKS, PolicyReason.J2_SUPPORTED),
        (PolicyAction.RECOMMEND_POLICY_RESTRICTION, PolicyReason.J2_UNRELATED),
        (PolicyAction.REFER_TO_BENEFITS, PolicyReason.J2_INCONSISTENT),
        (PolicyAction.REQUEST_PURPOSE_CLARIFICATION, PolicyReason.J2_UNCLEAR),
        (PolicyAction.REFER_TO_BENEFITS, PolicyReason.J2_SEMANTIC_LIMIT_REACHED),
        (PolicyAction.REQUEST_PURPOSE_CLARIFICATION, PolicyReason.J2_UNRELIABLE),
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class DecisionContext:
    """Supplied anchor and bounded recorded counts, without history provenance.

    Counts represent the existing persistence fields, after any applicable
    admission. They are not submission/retry totals. Construction neither accepts
    a response nor increments, clamps or reconstructs a count. Normally initialized
    anchors and values are required; bypassed initialization is outside contract.
    """

    anchor: EvidenceAnchor
    uncertain_item_corrections: int
    reliable_item_corrections: int
    category_corrections: int
    semantic_responses: int

    def __post_init__(self) -> None:
        if type(self.anchor) is not EvidenceAnchor:
            raise TypeError("Anchor must be an EvidenceAnchor.")
        for name, maximum in (
            ("uncertain_item_corrections", 1),
            ("reliable_item_corrections", 1),
            ("category_corrections", 2),
            ("semantic_responses", 2),
        ):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(f"{name} must be a built-in integer.")
            if not 0 <= value <= maximum:
                raise ValueError(f"{name} must be within [0, {maximum}].")


@dataclass(frozen=True, slots=True, repr=False)
class PolicyRecommendation:
    """Consistent action/reason pair, without policy provenance or claim authority."""

    action: PolicyAction
    reason: PolicyReason

    def __post_init__(self) -> None:
        if type(self.action) is not PolicyAction:
            raise TypeError("Action must be a PolicyAction.")
        if type(self.reason) is not PolicyReason:
            raise TypeError("Reason must be a PolicyReason.")
        if (self.action, self.reason) not in _APPROVED_PAIRS:
            raise ValueError("Action and reason must be an approved pair.")


def recommend_j1(
    *, result: InterpretedChoice, context: DecisionContext
) -> PolicyRecommendation:
    """Recommend a J1 next action from normally initialized supplied values.

    The caller establishes evidence applicability, provenance, prior admission
    and correct recorded counts, and handles explicit component inability before
    calling. Anchor equality is structural consistency, not continuing freshness.
    Terminal anchor statuses remain assessable offline without granting execution
    or application permission. Technical failures are not interpretation results.

    Specification sections 6-8 govern reliability-first routing and four separate
    limits. No JSON is parsed, thresholds recomputed, question issued or count
    changed. Repeated calls have no side effects; recommendations can become stale.
    """
    if type(result) is not InterpretedChoice:
        raise TypeError("Result must be an InterpretedChoice.")
    if type(context) is not DecisionContext:
        raise TypeError("Context must be a DecisionContext.")
    if result.request.question_kind != "J1":
        raise ValueError("Result must have question kind J1.")
    if context.anchor != result.request.anchor:
        raise ValueError("Context anchor must match the result anchor.")

    if not result.reliability.reliable:
        if context.uncertain_item_corrections == 1:
            return PolicyRecommendation(
                PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_UNCERTAIN_LIMIT_REACHED
            )
        return PolicyRecommendation(
            PolicyAction.REQUEST_ITEM_NAME_CORRECTION, PolicyReason.J1_UNRELIABLE
        )

    if result.covered_category is not None:
        if result.matches_selected_category:
            return PolicyRecommendation(
                PolicyAction.CONTINUE_TO_J2, PolicyReason.J1_MATCHING_COVERED_CATEGORY
            )
        if context.category_corrections == 2:
            return PolicyRecommendation(
                PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_CATEGORY_LIMIT_REACHED
            )
        return PolicyRecommendation(
            PolicyAction.REQUEST_CATEGORY_CORRECTION, PolicyReason.J1_CATEGORY_MISMATCH
        )

    if result.chosen_label == "OTHER":
        return PolicyRecommendation(
            PolicyAction.RECOMMEND_POLICY_RESTRICTION, PolicyReason.J1_OTHER
        )
    if context.reliable_item_corrections == 1:
        return PolicyRecommendation(
            PolicyAction.REFER_TO_BENEFITS, PolicyReason.J1_RELIABLE_ITEM_LIMIT_REACHED
        )
    if result.chosen_label == "INSUFFICIENT_INFORMATION":
        return PolicyRecommendation(
            PolicyAction.REQUEST_ITEM_NAME_CORRECTION,
            PolicyReason.J1_INSUFFICIENT_INFORMATION,
        )
    return PolicyRecommendation(
        PolicyAction.REQUEST_SINGLE_ITEM_CORRECTION, PolicyReason.J1_MIXED_ITEMS
    )
