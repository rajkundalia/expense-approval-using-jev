"""Snapshot-bound HTTP projections over existing application readers."""

import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal

from expense_approval._employee_action_store import active_report
from expense_approval.allowance_policy import (
    _amount_to_paise,
    _paise_to_decimal,
    get_allowance_period,
    get_allowance_policy,
)
from expense_approval.allowance_store import read_consumed_allowance
from expense_approval.api_allowance import current_message
from expense_approval.api_models import (
    ActionView,
    AllowancesView,
    AllowanceView,
    AnchorView,
    ClaimEvidence,
    ClaimSummary,
    ContextView,
    CounterView,
    CurrentClaim,
    ObligationView,
    RetryDescriptor,
    decimal_text,
)
from expense_approval.claim_input import ClaimInput, ReimbursementCategory
from expense_approval.claim_store import get_claim, list_claim_events
from expense_approval.employee_actions import benefits_team_guidance
from expense_approval.identity import normalize_identity_text
from expense_approval.revision_admission import (
    COUNTER_LIMITS,
    COUNTER_NAMES,
    RevisionAction,
)
from expense_approval.revision_context import (
    Applicability,
    assess_revision_action,
    parse_revision_context,
    read_current_revision_context,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_requests import (
    UnsupportedClaimEvidence,
    _extract_required_text,
    _read_evidence_fields,
)
from expense_approval.validation import parse_money

_MESSAGES = {
    "SEMANTIC_CLARIFICATION": "Please answer the outstanding policy clarification question.",
    "INITIAL_ALLOWANCE_EXCEEDED": "The request exceeds the remaining allowance.",
    "REVISION_ALLOWANCE_EXCEEDED": "The revised request exceeds the remaining allowance; the last valid evidence is preserved.",
    "PRE_EXECUTION_ALLOWANCE_EXCEEDED": "The remaining allowance was insufficient before evaluation.",
    "FINAL_ALLOWANCE_EXCEEDED": "The remaining allowance was insufficient at final processing.",
    "FINAL_DUPLICATE_CONFLICT": "Another claim blocks this invoice line.",
    "FINAL_CHECKS_PASSED": "Eligible for processing; this demo has not made a payment.",
    "CANCELLED_BY_EMPLOYEE": "The claim was cancelled.",
    "REVISION_ADMITTED_PENDING_EVALUATION": "The revision was accepted; no completed decision for it is implied.",
    "TECHNICAL_FAILURE": "A required semantic evaluation failed.",
    "EMPLOYEE_COMPONENT_INABILITY": "The employee reported that the component or its actual amount cannot be identified.",
    "J1_UNRELIABLE": "Please provide a more specific Invoice Item Name.",
    "J1_UNCERTAIN_LIMIT_REACHED": "Item classification remains uncertain after its correction opportunity.",
    "J1_CATEGORY_MISMATCH": "The item classification differs from the selected category; please correct the category.",
    "J1_CATEGORY_LIMIT_REACHED": "The category mismatch remains unresolved after the correction limit.",
    "J1_OTHER": "The item does not fall within the covered reimbursement categories.",
    "J1_INSUFFICIENT_INFORMATION": "Please identify the specific invoice item.",
    "J1_MIXED_ITEMS": "Please identify one eligible item or component and its actual amount; no allocation is inferred.",
    "J1_RELIABLE_ITEM_LIMIT_REACHED": "The specific item or component remains unresolved after its correction opportunity.",
    "J2_UNRELATED": "The stated purpose is excluded by the selected policy.",
    "J2_INCONSISTENT": "The stated purpose may be inconsistent with the item; this is not a finding of dishonesty.",
    "J2_UNCLEAR": "Please answer the outstanding policy clarification question.",
    "J2_UNRELIABLE": "The purpose assessment is uncertain; please answer the outstanding clarification question.",
    "J2_SEMANTIC_LIMIT_REACHED": "The semantic clarification remains unresolved after two accepted responses.",
}


def _money(value):
    return format(parse_money(value), ".2f")


def claim_summary(row):
    return ClaimSummary(
        anchor=AnchorView(
            claim_id=row["claim_id"],
            revision_id=row["current_revision_id"],
            evidence_version=row["current_evidence_version"],
            status=row["status"],
            state_version=row["state_version"],
        ),
        submitted_at=row["submitted_at"],
        original_submission_date=row["original_submission_date"],
        reason_code=row["reason_code"],
        message=_MESSAGES.get(
            row["reason_code"],
            "No completed decision is recorded."
            if row["status"] is None
            else "A claim outcome is recorded; consult its reason and available actions.",
        ),
        benefits_team_guidance=benefits_team_guidance(
            status=row["status"], reason_code=row["reason_code"]
        ),
        invoice_date=row["current_invoice_date"],
        reimbursement_category=row["current_reimbursement_category"],
        invoice_item_amount=_money(row["current_invoice_item_amount"]),
        requested_reimbursement=_money(row["current_requested_reimbursement"]),
    )


def _evidence(row, summary):
    # Reuse the engine's versioned evidence decoder. Unsupported captures remain
    # explicitly unsupported; normalized identity is not substituted as raw text.
    fields = _read_evidence_fields(row["current_raw_evidence_json"])
    texts = {}
    for name in (
        "employee_id",
        "merchant_name",
        "invoice_number",
        "invoice_item_name",
        "employee_justification",
    ):
        try:
            texts[name] = _extract_required_text(fields[name], name=name)
        except UnsupportedClaimEvidence:
            texts[name] = None
    evidence = ClaimEvidence(
        **texts,
        invoice_line_number=int(Decimal(row["invoice_line_number"])),
        **{
            name: getattr(summary, name)
            for name in (
                "invoice_date",
                "reimbursement_category",
                "invoice_item_amount",
                "requested_reimbursement",
            )
        },
    )
    current = (
        ClaimInput.model_validate(evidence.model_dump())
        if all(value is not None for value in texts.values())
        else None
    )
    return evidence, current


def _retry(connection, row, lookup, target, settings):
    if row["reason_code"] != "TECHNICAL_FAILURE" or lookup.context is None:
        return None
    # Select only the authoritative context's explicit association. Public
    # prerequisite assessment corroborates the named witness and source admission.
    event = next(
        (
            event
            for event in list_claim_events(connection, row["claim_id"])
            if event["event_id"] == lookup.event_id
        ),
        None,
    )
    if event is None or event["evaluation_id"] is None:
        return None
    from expense_approval.evaluation_store import get_evaluation

    evaluation = get_evaluation(connection, event["evaluation_id"])
    if evaluation is None or evaluation["question_kind"] not in ("J1", "J2"):
        raise ValueError("Authoritative technical context has no critical evaluation.")
    assessment = assess_semantic_prerequisites(
        connection,
        target=target.to_domain(),
        question_kind=evaluation["question_kind"],
        settings=settings,
        retry_evaluation_id=evaluation["evaluation_id"],
    )
    witness = assessment.retry
    return RetryDescriptor(
        target=target,
        admission_operation_id=assessment.admission.event_id
        if assessment.admission
        else None,
        question_kind=evaluation["question_kind"],
        failed_evaluation_id=evaluation["evaluation_id"],
        applicability=assessment.outcome.value,
        reason_code=assessment.reason_code.value,
        failure_kind=witness.failure_kind if witness else None,
        failure_reason=witness.failure_reason if witness else None,
        min_confidence=decimal_text(assessment.min_confidence),
        min_probability_margin=decimal_text(assessment.min_probability_margin),
    )


def current_claim(connection, *, claim_id, settings):
    """Project one consistent caller-owned snapshot, without provider access."""
    if not connection.in_transaction:
        raise ValueError("Current claim projection requires a snapshot.")
    row = get_claim(connection, claim_id)
    if row is None:
        raise LookupError("Claim does not exist.")
    summary = claim_summary(row)
    evidence, current = _evidence(row, summary)
    lookup = read_current_revision_context(connection, claim_id=claim_id)
    context = lookup.context
    obligation = context.obligation if context else None
    obligation_view = None
    if obligation:
        values = asdict(obligation)
        values["fields"] = dict(obligation.fields)
        obligation_view = ObligationView(**values)
    report = active_report(connection, lookup.event_id, context) if context else None
    semantic_id = context.last_semantic_decision_event_id if context else None
    attribution = None
    if semantic_id:
        # This field names a semantic context event, not its application's
        # operation ID. Its origin/lineage was corroborated by the context reader.
        event = next(
            event
            for event in list_claim_events(connection, claim_id)
            if event["event_id"] == semantic_id
        )
        source = parse_revision_context(
            json.dumps(json.loads(event["details_json"])["context_after"])
        ).state.anchor
        target = summary.anchor.to_domain()
        attribution = (
            "CURRENT"
            if source == target
            else "HISTORICAL_STATE"
            if (source.revision_id, source.evidence_version)
            == (target.revision_id, target.evidence_version)
            else "HISTORICAL_EVIDENCE"
        )
    editable = row["status"] in ("NEED_INFO", "HUMAN_REVIEW")
    actions = []
    for action in RevisionAction:
        assessment = (
            assess_revision_action(
                context=context, action=action, current=current, candidate=current
            )
            if editable and context is not None and current is not None
            else None
        )
        available = (
            assessment is not None
            and assessment.applicability is Applicability.APPLICABLE
        )
        reason = (
            assessment.reason_code.value
            if assessment and assessment.reason_code
            else None
            if available
            else "STATE_NOT_EDITABLE"
            if not editable
            else lookup.reason_code.value
            if lookup.reason_code
            else "CURRENT_EVIDENCE_UNSUPPORTED"
        )
        actions.append(
            ActionView(
                action=action.value,
                available=available,
                reason_code=reason,
                requires_candidate_validation=available,
            )
        )
    actions.append(
        ActionView(
            action="CANCELLATION",
            available=editable,
            reason_code=None if editable else "STATE_NOT_EDITABLE",
        )
    )
    actions.append(
        ActionView(
            action="COMPONENT_INABILITY",
            available=editable and context is not None,
            reason_code=None
            if editable and context is not None
            else "STATE_NOT_EDITABLE"
            if not editable
            else lookup.reason_code.value,
        )
    )
    retry = _retry(connection, row, lookup, summary.anchor, settings)
    retry_available = (
        retry is not None and retry.applicability == PrerequisiteOutcome.ELIGIBLE.value
    )
    actions.append(
        ActionView(
            action="TECHNICAL_RETRY",
            available=retry_available,
            reason_code=None
            if retry_available
            else retry.reason_code
            if retry
            else lookup.reason_code.value
            if lookup.reason_code
            else "NO_APPLICABLE_TECHNICAL_FAILURE",
        )
    )
    return CurrentClaim(
        **(
            summary.model_dump()
            | {
                "message": current_message(
                    connection, summary.anchor, summary.reason_code
                )
                or summary.message
            }
        ),
        evidence=evidence,
        evidence_support="SUPPORTED" if current is not None else "UNSUPPORTED",
        counters={
            name: CounterView(used=row[name], limit=limit)
            for name, limit in zip(COUNTER_NAMES, COUNTER_LIMITS, strict=True)
        },
        context=ContextView(
            event_id=lookup.event_id,
            mode=context.mode.value if context else None,
            reason_code=lookup.reason_code.value if lookup.reason_code else None,
            obligation=obligation_view,
            last_semantic_decision_event_id=semantic_id,
            last_semantic_decision_attribution=attribution,
            active_inability_operation_id=report.command.operation_id
            if report
            else None,
        ),
        actions=actions,
        technical_retry=retry,
    )


def allowances(connection, *, employee_id: str, invoice_date: date):
    employee = normalize_identity_text(employee_id)
    items = []
    for category in ReimbursementCategory:
        policy = get_allowance_policy(category)
        period = get_allowance_period(category, invoice_date)
        consumed = remaining = None
        if policy.cap is not None:
            consumed = read_consumed_allowance(
                connection, employee_id=employee, category=category, period=period
            )
            remaining = _paise_to_decimal(
                _amount_to_paise(policy.cap) - _amount_to_paise(consumed)
            )
        items.append(
            AllowanceView(
                category=category,
                period_kind=period.kind.value if period else None,
                year=period.year if period else None,
                month=period.month if period else None,
                cap=_money(policy.cap) if policy.cap is not None else None,
                consumed=decimal_text(consumed) if consumed is not None else None,
                remaining=decimal_text(remaining) if remaining is not None else None,
            )
        )
    return AllowancesView(employee_id=employee, invoice_date=invoice_date, items=items)
