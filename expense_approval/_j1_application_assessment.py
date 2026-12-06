"""Application authority from facts, separately from execution eligibility."""

from expense_approval import j1_application as app
from expense_approval._j1_application_financial import (
    _observe_financial,
    _preflight_financial,
)
from expense_approval._revision_admission_store import _blocking_owner
from expense_approval._semantic_prerequisite_eligibility import _reconstruct_candidate
from expense_approval._semantic_prerequisite_reader import _read_prerequisite_snapshot
from expense_approval.decision_policy import DecisionContext, PolicyAction, recommend_j1
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)


def _assess(connection, command, execution):
    # Read all independent current facts even when original source is opaque.
    snapshot = _read_prerequisite_snapshot(connection, target=command.target)
    _reconstruct_candidate(snapshot.current)
    owner = _blocking_owner(
        connection, snapshot.current.identity, command.target.claim_id
    )
    # Preflight financial integrity independently of controlled source/context
    # blockers. These observations are retained only if that stage is reached.
    financial_supported = _preflight_financial(connection, snapshot.current)
    context = snapshot.context
    observation = (
        app.ContextObservation(
            app.ObservationSupport.SUPPORTED, context.event_id, context.context
        )
        if context is not None
        else app.ContextObservation(app.ObservationSupport.ABSENT)
        if snapshot.context_reason is None
        else app.ContextObservation(app.ObservationSupport.UNSUPPORTED)
    )
    blocker = {
        Status.ABSENT: app.ApplicationBlocker.SOURCE_UNPROVEN,
        Status.ADMITTED_ONLY: app.ApplicationBlocker.SOURCE_PENDING,
        Status.COMPLETED_UNATTESTED: app.ApplicationBlocker.COMPLETED_UNATTESTED,
        Status.UNSUPPORTED: app.ApplicationBlocker.SOURCE_UNSUPPORTED,
    }.get(execution.status)
    result = None
    if execution.status is Status.CAPTURED:
        a, capture = execution.admission.assessment, execution.capture
        if capture.disposition is not None:
            blocker = app.ApplicationBlocker.STALE_CAPTURE
        elif capture.failure_code is not None:
            blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
        else:
            try:
                result = InterpretedChoice(
                    request=a.request,
                    response_json=capture.response_json,
                    min_confidence=a.min_confidence,
                    min_probability_margin=a.min_probability_margin,
                )
            except ResponseInterpretationError:
                blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
    if blocker is None:
        if (
            snapshot.admission is None
            or snapshot.admission_reason is not None
            or snapshot.evidence_reason is not None
        ):
            blocker = app.ApplicationBlocker.CURRENT_EVIDENCE_UNSUPPORTED
        elif snapshot.context_reason is not None:
            blocker = app.ApplicationBlocker.CONTEXT_UNPROVEN
        elif (
            context is not None
            and context.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        ):
            blocker = app.ApplicationBlocker.EMPLOYEE_RESPONSE_REQUIRED
        elif command.target.status not in (None, "NEED_INFO", "HUMAN_REVIEW") or (
            context is not None
            and context.context.mode
            not in (ContextMode.AWAITING_EVALUATION, ContextMode.NO_EMPLOYEE_ACTION)
        ):
            blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
        elif owner is not None:
            blocker = app.ApplicationBlocker.IDENTITY_BLOCKED
    recommendation = None
    if blocker is None:
        counts = snapshot.current.counters
        recommendation = recommend_j1(
            result=result,
            context=DecisionContext(
                command.target,
                counts.uncertain_item_corrections,
                counts.reliable_item_corrections,
                counts.category_corrections,
                counts.semantic_responses,
            ),
        )
        if (
            context is not None
            and context.context.mode is ContextMode.NO_EMPLOYEE_ACTION
            and (
                context.context.state.reason_code != "TECHNICAL_FAILURE"
                or execution.admission.assessment.retry is None
                or recommendation.action is PolicyAction.CONTINUE_TO_J2
            )
        ):
            # Slice 3 owns successful matching recovery issuance. Other
            # supported semantic results still use the ordinary J1 matrix.
            blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
    if blocker is not None:
        financial = app.FinancialObservation(app.ObservationSupport.NOT_ASSESSED)
    else:
        financial = _observe_financial(
            connection, snapshot.current, supported=financial_supported
        )
        if financial.support is app.ObservationSupport.UNSUPPORTED:
            blocker = app.ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
        elif (
            command.min_confidence,
            command.min_probability_margin,
        ) != (a.min_confidence, a.min_probability_margin):
            blocker = app.ApplicationBlocker.THRESHOLDS_CHANGED
    assessment = app.J1ApplicationAssessment(
        command.target,
        app.AssessmentOutcome.READY
        if blocker is None
        else app.AssessmentOutcome.BLOCKED,
        blocker,
        execution.status,
        financial,
        snapshot.admission.event_id if snapshot.admission else None,
        owner if blocker is app.ApplicationBlocker.IDENTITY_BLOCKED else None,
    )
    return (
        assessment,
        observation,
        recommendation if blocker is None else None,
        snapshot.current,
    )
