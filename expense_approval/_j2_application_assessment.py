"""J2 application authority; execution eligibility is a separate contract."""

import sqlite3

from expense_approval import j2_application as app
from expense_approval._j1_application_financial import (
    _observe_financial,
    _preflight_financial,
)
from expense_approval._revision_admission_store import _blocking_owner
from expense_approval._semantic_prerequisite_eligibility import _reconstruct_candidate
from expense_approval._semantic_prerequisite_reader import _read_prerequisite_snapshot
from expense_approval.decision_policy import DecisionContext, recommend_j2
from expense_approval.historical_j1 import J1HistoryOutcome, resolve_historical_j1
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_execution import ExecutionProvenanceLookup
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)
from expense_approval.settings import Settings


def _assess(
    connection: sqlite3.Connection,
    command: app.J2ApplicationCommand,
    execution: ExecutionProvenanceLookup,
):
    snapshot = _read_prerequisite_snapshot(connection, target=command.target)
    _reconstruct_candidate(snapshot.current)
    owner = _blocking_owner(
        connection, snapshot.current.identity, command.target.claim_id
    )
    context = snapshot.context
    observation = (
        app.ContextObservation(
            app.ObservationSupport.SUPPORTED, context.event_id, context.context
        )
        if context
        else app.ContextObservation(
            app.ObservationSupport.ABSENT
            if snapshot.context_reason is None
            else app.ObservationSupport.UNSUPPORTED
        )
    )
    blocker = {
        Status.ABSENT: app.ApplicationBlocker.SOURCE_UNPROVEN,
        Status.ADMITTED_ONLY: app.ApplicationBlocker.SOURCE_PENDING,
        Status.COMPLETED_UNATTESTED: app.ApplicationBlocker.COMPLETED_UNATTESTED,
        Status.UNSUPPORTED: app.ApplicationBlocker.SOURCE_UNSUPPORTED,
    }.get(execution.status)
    result = failure = resolution = None
    saved_j1 = None
    if execution.status is Status.CAPTURED:
        admission, capture = execution.admission, execution.capture
        saved_j1 = admission.selected_j1_evaluation_id
        if capture.disposition is not None:
            blocker = app.ApplicationBlocker.STALE_CAPTURE
        elif capture.failure_code is not None:
            failure = app.J2ApplicationFailure("RECORDED_FAILURE", capture.failure_code)
        else:
            try:
                result = InterpretedChoice(
                    request=admission.assessment.request,
                    response_json=capture.response_json,
                    min_confidence=admission.assessment.min_confidence,
                    min_probability_margin=admission.assessment.min_probability_margin,
                )
            except ResponseInterpretationError as error:
                failure = app.J2ApplicationFailure(error.kind, error.reason)
    if blocker is None:
        if (
            snapshot.admission is None
            or snapshot.admission_reason is not None
            or snapshot.evidence_reason is not None
        ):
            blocker = app.ApplicationBlocker.CURRENT_EVIDENCE_UNSUPPORTED
        elif snapshot.context_reason is not None:
            blocker = app.ApplicationBlocker.CONTEXT_UNPROVEN
        elif context and context.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION:
            blocker = app.ApplicationBlocker.EMPLOYEE_RESPONSE_REQUIRED
        elif command.target.status not in (None, "NEED_INFO", "HUMAN_REVIEW") or (
            context
            and context.context.mode
            not in (ContextMode.AWAITING_EVALUATION, ContextMode.NO_EMPLOYEE_ACTION)
        ):
            blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
        elif owner is not None:
            blocker = app.ApplicationBlocker.IDENTITY_BLOCKED
        elif context and context.context.mode is ContextMode.NO_EMPLOYEE_ACTION:
            from expense_approval._j2_application_origin import require_named_retry

            if not require_named_retry(connection, execution.admission, context):
                blocker = app.ApplicationBlocker.NO_APPLICATION_AUTHORITY
    if blocker is None:
        from expense_approval._j2_application_origin import require_semantic_lineage
        from expense_approval.semantic_requests import UnsupportedClaimEvidence

        try:
            require_semantic_lineage(connection, context.context if context else None)
        except UnsupportedClaimEvidence:
            blocker = app.ApplicationBlocker.CONTEXT_UNPROVEN
    if blocker is None and failure is None:
        source = execution.admission.assessment
        if (command.min_confidence, command.min_probability_margin) != (
            source.min_confidence,
            source.min_probability_margin,
        ):
            blocker = app.ApplicationBlocker.THRESHOLDS_CHANGED
        else:
            settings = Settings(
                jev_min_confidence=float(command.min_confidence),
                jev_min_probability_margin=float(command.min_probability_margin),
            )
            resolution = resolve_historical_j1(
                connection, target=command.target, settings=settings
            )
            if resolution.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE:
                blocker = app.ApplicationBlocker.J1_PREREQUISITE_UNSUPPORTED
            elif resolution.selected_evaluation_id != saved_j1:
                blocker = app.ApplicationBlocker.J1_SELECTION_CHANGED
            elif not resolution.satisfies_j2_prerequisite:
                blocker = app.ApplicationBlocker.J1_PREREQUISITE_NOT_SATISFIED
    financial = app.FinancialObservation(app.ObservationSupport.NOT_ASSESSED)
    recommendation = None
    if blocker is None:
        observed = _observe_financial(
            connection,
            snapshot.current,
            supported=_preflight_financial(connection, snapshot.current),
        )
        financial = app.FinancialObservation(
            app.ObservationSupport(observed.support.value), observed.assessment
        )
        if financial.support is app.ObservationSupport.UNSUPPORTED:
            blocker = app.ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
        elif failure is None:
            counts = snapshot.current.counters
            recommendation = recommend_j2(
                result=result,
                prerequisite_j1=resolution.interpreted_result,
                context=DecisionContext(
                    command.target,
                    counts.uncertain_item_corrections,
                    counts.reliable_item_corrections,
                    counts.category_corrections,
                    counts.semantic_responses,
                ),
            )
    assessment = app.J2ApplicationAssessment(
        command.target,
        app.AssessmentOutcome.READY
        if blocker is None
        else app.AssessmentOutcome.BLOCKED,
        blocker,
        execution.status,
        financial,
        snapshot.admission.event_id if snapshot.admission else None,
        owner if blocker is app.ApplicationBlocker.IDENTITY_BLOCKED else None,
        saved_j1,
        resolution,
    )
    return (
        assessment,
        observation,
        recommendation,
        snapshot.current,
        failure if blocker is None else None,
    )
