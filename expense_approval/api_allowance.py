"""Recorded allowance explanations only; never calculate a fresh balance."""

from expense_approval.allowance_policy import AllowanceOutcome
from expense_approval.api_models import decimal_text
from expense_approval.final_processing import FinalProcessingRecord
from expense_approval.initial_admission import (
    InitialAdmissionResult,
    _validate_allowance_value,
)
from expense_approval.pre_execution_allowance import PreExecutionRestrictionRecord
from expense_approval.revision_admission import RevisionAdmissionResult

REASONS = frozenset(
    {
        "INITIAL_ALLOWANCE_EXCEEDED",
        "REVISION_ALLOWANCE_EXCEEDED",
        "PRE_EXECUTION_ALLOWANCE_EXCEEDED",
        "FINAL_ALLOWANCE_EXCEEDED",
    }
)
UNAVAILABLE = "The recorded allowance-restriction amount explanation is unavailable."


def restriction_message(record):
    """Format a supported typed producer, not any observed financial deficit.

    Fresh callers pass committed service results; historical callers first use
    the existing corroborated readers. Value checks establish no DB provenance.
    """
    revision = False
    if type(record) is InitialAdmissionResult:
        reason = record.reason_code.value
        expected = "INITIAL_ALLOWANCE_EXCEEDED"
        assessment = record.allowance
        outcome = "POLICY_RESTRICTION"
    elif type(record) is RevisionAdmissionResult:
        reason = record.reason_code.value
        expected = "REVISION_ALLOWANCE_EXCEEDED"
        assessment = record.allowance
        outcome = "POLICY_RESTRICTION"
        revision = True
    elif type(record) is PreExecutionRestrictionRecord:
        reason = record.reason
        expected = "PRE_EXECUTION_ALLOWANCE_EXCEEDED"
        assessment = record.assessment.allowance if record.assessment else None
        outcome = "RESTRICTED"
    elif type(record) is FinalProcessingRecord:
        reason = record.reason
        expected = "FINAL_ALLOWANCE_EXCEEDED"
        assessment = record.financial.assessment
        outcome = "POLICY_RESTRICTION"
    else:
        return None
    if reason != expected:
        return None
    _validate_allowance_value(assessment)
    if (
        record.outcome.value != outcome
        or assessment.outcome is not AllowanceOutcome.EXCEEDS_ALLOWANCE
        or assessment.period is None
    ):
        raise ValueError("Allowance restriction contradicts its saved assessment.")
    period = assessment.period
    calendar = str(period.year)
    if period.month is not None:
        calendar += f"-{period.month:02d}"
    subject = "The attempted revision requested" if revision else "Requested"
    message = (
        f"{subject} INR {decimal_text(assessment.requested)}, exceeding the recorded "
        f"remaining allowance of INR {decimal_text(assessment.remaining)} for "
        f"{assessment.category.value} ({period.kind.value} {calendar})."
    )
    if revision:
        message += " The last valid accepted evidence is preserved."
    return message


def select_current_producer(operations, anchor):
    """The same complete-anchor selection for current and developer views."""
    producers = [
        op
        for op in operations
        if op.support == "SUPPORTED" and op.produces_state and op.after == anchor
    ]
    if len(producers) > 1:
        raise ValueError("Multiple current state producers.")
    return producers[0] if producers else None


def producer_message(producer, reason):
    if reason not in REASONS:
        return None
    if producer is None:
        return UNAVAILABLE
    if producer.reason_code != reason or not producer.is_decision:
        raise ValueError("Current allowance restriction contradicts its producer.")
    return producer.message or UNAVAILABLE


def current_message(connection, anchor, reason):
    if reason not in REASONS:
        return None
    # Lazy import avoids the existing history -> command -> current-read import
    # cycle. Project operations only, not evaluations/diagnostics or full history.
    from expense_approval.api_history import _operation
    from expense_approval.claim_store import list_claim_events, list_claim_revisions

    revisions = list_claim_revisions(connection, anchor.claim_id)
    operations = []
    for event in list_claim_events(connection, anchor.claim_id):
        view, _ = _operation(connection, event, anchor.to_domain(), revisions)
        if view is not None:
            operations.append(view)
    # Inspect the entire scope before selecting: unsupported rows never hide a
    # later malformed row or multiple independently corroborated producers.
    return producer_message(select_current_producer(operations, anchor), reason)
