"""Snapshot-bound historical presentation; no routing, dispatch or repair."""

import json
from dataclasses import asdict

from expense_approval import api_reads
from expense_approval._revision_admission_replay import _corroborate_revision_receipt
from expense_approval._semantic_execution_codec import _decode, _object
from expense_approval.api_allowance import (
    UNAVAILABLE,
    producer_message,
    restriction_message,
    select_current_producer,
)
from expense_approval.api_commands import _initial_anchor
from expense_approval.api_history_models import (
    ChoiceHistoryView,
    ClaimHistoryView,
    DecisionDetailsView,
    DiagnosticHistoryView,
    EvaluationHistoryView,
    EventHistoryView,
    FailureHistoryView,
    J1ReuseView,
    OperationHistoryView,
    RevisionHistoryView,
)
from expense_approval.api_models import AnchorView, decimal_text
from expense_approval.claim_changes import _validate_receipt
from expense_approval.claim_store import (
    get_claim,
    list_claim_events,
    list_claim_revisions,
)
from expense_approval.diagnostic_requests import (
    J4_DISCLAIMER,
    build_j3_request,
    build_j4_request,
)
from expense_approval.diagnostic_runtime import (
    UnsupportedDiagnosticHistory,
    read_diagnostic,
)
from expense_approval.employee_actions import (
    UnsupportedComponentInabilityHistory,
    benefits_team_guidance,
    read_component_inability,
)
from expense_approval.evaluation_store import list_claim_evaluations
from expense_approval.final_processing import (
    UnsupportedFinalProcessingHistory,
    read_final_processing,
)
from expense_approval.initial_admission import (
    _capture,
    _read_initial_receipt,
    _strict_json,
)
from expense_approval.j1_application import (
    UnsupportedJ1ApplicationHistory,
    read_j1_application,
)
from expense_approval.j2_application import (
    UnsupportedJ2ApplicationHistory,
    read_j2_application,
)
from expense_approval.pre_execution_allowance import (
    UnsupportedPreExecutionRestrictionHistory,
    read_pre_execution_restriction,
)
from expense_approval.revision_context import read_current_revision_context
from expense_approval.semantic_execution import (
    UnsupportedExecutionProvenance,
    read_execution_provenance,
)
from expense_approval.semantic_requests import (
    UnsupportedClaimEvidence,
)

_READERS = {
    "J1_OUTCOME_APPLICATION_RECORDED": read_j1_application,
    "J2_OUTCOME_APPLICATION_RECORDED": read_j2_application,
    "FINAL_PROCESSING_RECORDED": read_final_processing,
    "PRE_EXECUTION_ALLOWANCE_RECORDED": read_pre_execution_restriction,
    "CLAIM_EMPLOYEE_INABILITY_RECORDED": read_component_inability,
}
_UNSUPPORTED = (
    UnsupportedJ1ApplicationHistory,
    UnsupportedJ2ApplicationHistory,
    UnsupportedFinalProcessingHistory,
    UnsupportedPreExecutionRestrictionHistory,
    UnsupportedComponentInabilityHistory,
    UnsupportedExecutionProvenance,
    UnsupportedClaimEvidence,
)


def _anchor(value):
    return AnchorView(**asdict(value)) if value is not None else None


def _attribution(source, current):
    if source == current:
        return "CURRENT"
    if (source.revision_id, source.evidence_version) == (
        current.revision_id,
        current.evidence_version,
    ):
        return "HISTORICAL_STATE"
    return "HISTORICAL_EVIDENCE"


def _reuse(history):
    if history is None:
        return None
    return J1ReuseView(
        target=_anchor(history.target_anchor),
        source=_anchor(history.source_anchor),
        selected_evaluation_id=history.selected_evaluation_id,
        outcome=history.outcome.value,
        reason_code=history.reason_code.value,
        historically_applicable=history.historically_applicable,
        reuse_eligible=history.reuse_eligible,
        satisfies_j2_prerequisite=history.satisfies_j2_prerequisite,
        evidence_interval=[
            asdict(reference) for reference in history.evidence_interval
        ],
        min_confidence=decimal_text(history.min_confidence),
        min_probability_margin=decimal_text(history.min_probability_margin),
    )


def _message(reason):
    return api_reads._MESSAGES.get(
        reason, "A recorded operation is available; consult its outcome and reason."
    )


def _operation(connection, event, current, revisions):
    """Read only supported receipt families; opaque event details stay private."""
    kind, identifier = event["event_kind"], event["event_id"]
    base = dict(operation_id=identifier, kind=kind, occurred_at=event["occurred_at"])
    unavailable = (
        UNAVAILABLE
        if kind
        in (
            "INITIAL_CLAIM_RESTRICTED",
            "CLAIM_REVISION_RESTRICTED",
            "PRE_EXECUTION_ALLOWANCE_RECORDED",
            "FINAL_PROCESSING_RECORDED",
        )
        and event["to_status"] == "POLICY_RESTRICTION"
        else None
    )
    record = None
    before = after = target = None
    evaluation = j2_id = selected_j1 = handoff = None
    reuse = None
    contexts, issues = [], []
    attempted = None
    decision = produces = False
    try:
        if kind in _READERS:
            record = _READERS[kind](connection, operation_id=identifier)
            before, after, target = (
                record.before.anchor,
                record.after.anchor,
                record.command.target,
            )
            outcome, reason = record.outcome.value, record.reason
            produces = before != after
            evaluation = getattr(record.command, "evaluation_id", None)
            handoff = getattr(record.command, "handoff_operation_id", None)
            for name in ("issued_context_event_id", "terminal_decision_event_id"):
                value = getattr(record, name, None)
                if value is not None:
                    contexts.append(value)
            if kind == "J2_OUTCOME_APPLICATION_RECORDED":
                j2_id = evaluation
                selected_j1 = (
                    record.assessment.saved_j1_evaluation_id
                    if record.assessment
                    else None
                )
                reuse = (
                    _reuse(record.assessment.current_j1) if record.assessment else None
                )
            elif kind == "FINAL_PROCESSING_RECORDED" and record.handoff is not None:
                j2_id = record.handoff.command.evaluation_id
                selected_j1 = (
                    record.authority.saved_j1_evaluation_id
                    if record.authority
                    else None
                )
                reuse = (
                    _reuse(record.authority.current_j1) if record.authority else None
                )
            decision = (
                kind
                in (
                    "J1_OUTCOME_APPLICATION_RECORDED",
                    "J2_OUTCOME_APPLICATION_RECORDED",
                )
                and outcome == "APPLIED"
            )
            decision |= kind == "FINAL_PROCESSING_RECORDED" and outcome in (
                "PROCESSABLE",
                "POLICY_RESTRICTION",
            )
            decision |= (
                kind == "PRE_EXECUTION_ALLOWANCE_RECORDED" and outcome == "RESTRICTED"
            )
            decision |= (
                kind == "CLAIM_EMPLOYEE_INABILITY_RECORDED" and outcome == "REFERRED"
            )
        elif kind in ("INITIAL_CLAIM_ADMITTED", "INITIAL_CLAIM_RESTRICTED"):
            node = _strict_json(event["details_json"])
            if (
                node.get("format") != "initial-admission-receipt"
                or node.get("version") != 1
            ):
                return OperationHistoryView(
                    **base, support="UNSUPPORTED", message=unavailable
                ), None
            record, _, _ = _read_initial_receipt(connection, event)
            after = _initial_anchor(record)
            outcome, reason = record.outcome.value, record.reason_code.value
            produces = True
            decision = outcome == "POLICY_RESTRICTION"
        elif kind in (
            "CLAIM_REVISION_ADMITTED",
            "CLAIM_REVISION_RESTRICTED",
            "CLAIM_REVISION_ADMISSION_REJECTED",
        ):
            node = _strict_json(event["details_json"])
            if (
                node.get("format") != "revision-admission-receipt"
                or node.get("version") != 1
            ):
                return OperationHistoryView(
                    **base, support="UNSUPPORTED", message=unavailable
                ), None
            _, record, _ = _corroborate_revision_receipt(connection, event)
            before, after, target = (
                record.before.anchor,
                record.after.anchor,
                record.expected_anchor,
            )
            outcome, reason = record.outcome.value, record.reason_code.value
            produces = before != after
            contexts = (
                [record.context_after_event_id] if record.context_after_event_id else []
            )
            attempted = record.attempted_revision_id
            issues = [asdict(issue) for issue in record.validation_issues]
            decision = outcome == "POLICY_RESTRICTION"
        elif kind in (
            "CLAIM_CANCELLED",
            "CLAIM_CHANGE_REJECTED",
            "CLAIM_CORRECTION_ACCEPTED",
        ):
            node = _strict_json(event["details_json"])
            if node.get("format") != "claim-change-receipt" or node.get("version") != 1:
                return OperationHistoryView(**base, support="UNSUPPORTED"), None
            # Existing read-only receipt validator; never invoke a command to read.
            record, _ = _validate_receipt(node, event, node["request"].keys())
            revision = next(
                row
                for row in revisions
                if row["evidence_version"] == record.evidence_version_after
            )
            after = AnchorView(
                claim_id=event["claim_id"],
                revision_id=revision["revision_id"],
                evidence_version=record.evidence_version_after,
                status=record.status_after,
                state_version=record.state_version_after,
            ).to_domain()
            outcome, reason = record.outcome, record.reason_code
            produces = outcome in ("ACCEPTED", "CANCELLED")
            decision = outcome == "CANCELLED"
        else:
            return None, None
    except _UNSUPPORTED:
        return OperationHistoryView(
            **base, support="UNSUPPORTED", message=unavailable
        ), None
    return OperationHistoryView(
        **base,
        support="SUPPORTED",
        outcome=outcome,
        reason_code=reason,
        message=restriction_message(record) or _message(reason),
        benefits_team_guidance=benefits_team_guidance(
            status=after.status, reason_code=reason
        ),
        before=_anchor(before),
        after=_anchor(after),
        target=_anchor(target),
        attribution=_attribution(after, current),
        produces_state=produces,
        is_decision=decision,
        evaluation_id=evaluation,
        j2_evaluation_id=j2_id,
        selected_j1_evaluation_id=selected_j1,
        handoff_operation_id=handoff,
        context_event_ids=contexts,
        j1_reuse=reuse,
        attempted_revision_id=attempted,
        validation_issues=issues,
    ), record


def _choice(capture):
    saved = _object(capture.interpretation_json)
    if saved["status"] == "INTERPRETATION_ERROR":
        return None, FailureHistoryView(kind=saved["kind"], reason_code=saved["reason"])
    # The public provenance reader has corroborated this saved document against
    # its source response and saved thresholds. Decode that document, never use
    # today's Settings or rerun current routing/applicability selection.
    result = _decode(saved["result"])
    reliability = result.reliability
    return ChoiceHistoryView(
        model_version=result.response_model,
        interpreter_revision=result.interpretation_revision,
        chosen_label=result.chosen_label,
        confidence=decimal_text(reliability.confidence),
        probabilities={
            label: decimal_text(value) for label, value in result.probabilities
        },
        min_confidence=decimal_text(result.min_confidence),
        min_probability_margin=decimal_text(result.min_probability_margin),
        margin=decimal_text(reliability.margin),
        confidence_passes=reliability.confidence_passes,
        margin_passes=reliability.margin_passes,
        reliable=reliability.reliable,
    ), None


def _evaluation(connection, row, current, operations, diagnostics):
    base = dict(
        evaluation_id=row["evaluation_id"],
        evaluation_run_id=row["evaluation_run_id"],
        question_kind=row["question_kind"],
        model_version=row["model_version"],
        question_revision=row["question_revision"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        stored_disposition=row["write_disposition"],
        stored_evidence_version=row["evidence_version"],
        stored_expected_status=row["expected_status"],
        stored_expected_state_version=row["expected_state_version"],
    )
    if row["question_kind"] not in ("J1", "J2"):
        diagnostic = diagnostics[row["evaluation_id"]]
        return EvaluationHistoryView(
            **base,
            support=diagnostic.support,
            provenance_status="DIAGNOSTIC"
            if diagnostic.support == "SUPPORTED"
            else "UNSUPPORTED",
            completion=diagnostic.completion,
            input_anchor=diagnostic.anchor,
            attribution=diagnostic.attribution,
            interpreter_revision=diagnostic.interpreter_revision,
            failure=diagnostic.failure,
        )
    try:
        lookup = read_execution_provenance(
            connection, evaluation_id=row["evaluation_id"]
        )
    except UnsupportedExecutionProvenance:
        lookup = None
    if lookup is None or lookup.admission is None:
        return EvaluationHistoryView(
            **base,
            support="UNSUPPORTED",
            provenance_status=lookup.status.value if lookup else "UNSUPPORTED",
            completion="INCOMPLETE"
            if row["completed_at"] is None
            else "COMPLETED_UNATTESTED",
        )
    admission, capture = lookup.admission, lookup.capture
    assessment = admission.assessment
    applications = [
        op.operation_id
        for op in operations
        if op.support == "SUPPORTED" and op.evaluation_id == row["evaluation_id"]
    ]
    finalizations = [
        op.operation_id
        for op in operations
        if op.support == "SUPPORTED"
        and op.kind == "FINAL_PROCESSING_RECORDED"
        and op.j2_evaluation_id == row["evaluation_id"]
    ]
    handed_off = any(
        op.operation_id in applications and op.outcome == "HANDOFF" for op in operations
    )
    choice = failure = None
    if capture is not None:
        if capture.failure_code:
            failure = FailureHistoryView(
                kind="PROVIDER_FAILURE", reason_code=capture.failure_code
            )
        else:
            choice, failure = _choice(capture)
    return EvaluationHistoryView(
        **base,
        support="SUPPORTED",
        provenance_status=lookup.status.value,
        completion="INCOMPLETE"
        if capture is None
        else "FAILURE"
        if failure
        else "CAPTURED",
        input_anchor=_anchor(assessment.target_anchor),
        observed_capture_anchor=_anchor(capture.observed_anchor) if capture else None,
        attribution=_attribution(assessment.target_anchor, current),
        admission_event_id=assessment.admission.event_id,
        retry_evaluation_id=assessment.retry_evaluation_id,
        retry_witness=asdict(assessment.retry) if assessment.retry else None,
        selected_j1_evaluation_id=admission.selected_j1_evaluation_id,
        j1_reuse=_reuse(assessment.historical_j1),
        interpreter_revision=capture.interpretation_revision if capture else None,
        min_confidence=decimal_text(assessment.min_confidence),
        min_probability_margin=decimal_text(assessment.min_probability_margin),
        choice=choice,
        failure=failure,
        application_operation_ids=applications,
        application_completion="RECORDED" if applications else "ABSENT",
        finalization_operation_ids=finalizations,
        finalization_completion="RECORDED"
        if finalizations
        else "ABSENT"
        if row["question_kind"] == "J2" and handed_off
        else "NOT_APPLICABLE",
    )


def _diagnostic(connection, row):
    try:
        record = read_diagnostic(connection, evaluation_id=row["evaluation_id"])
    except (UnsupportedDiagnosticHistory, *_UNSUPPORTED):
        return DiagnosticHistoryView(
            evaluation_id=row["evaluation_id"],
            question_kind=row["question_kind"],
            support="UNSUPPORTED",
            completion="UNSUPPORTED",
            display_status="UNSUPPORTED",
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            stored_disposition=row["write_disposition"],
        )
    request = record.request
    failure = (
        FailureHistoryView(kind="PROVIDER_FAILURE", reason_code=record.failure_code)
        if record.failure_code
        else FailureHistoryView(
            kind=record.interpretation_failure.kind,
            reason_code=record.interpretation_failure.reason,
        )
        if record.interpretation_failure
        else None
    )
    finding = record.finding
    return DiagnosticHistoryView(
        evaluation_id=record.evaluation_id,
        question_kind=request.question_kind,
        support="SUPPORTED",
        completion=record.completion.value,
        display_status=record.display_status,
        model_version=request.model_version,
        question_revision=request.question_revision,
        interpreter_revision=request.interpretation_revision,
        subject_event_id=request.subject_event_id,
        anchor=_anchor(request.anchor),
        attribution=record.attribution.value,
        provenance=asdict(request.provenance),
        evidence=asdict(request.evidence),
        earlier_evidence=asdict(request.earlier_evidence)
        if request.earlier_evidence
        else None,
        started_at=record.started_at,
        completed_at=record.completed_at,
        stored_disposition=record.disposition,
        probability=decimal_text(finding.value)
        if finding and request.question_kind == "J3"
        else None,
        score=decimal_text(finding.value)
        if finding and request.question_kind == "J4"
        else None,
        confidence=decimal_text(finding.confidence)
        if finding and finding.confidence is not None
        else None,
        probabilities={
            str(level): decimal_text(value) for level, value in finding.probabilities
        }
        if finding and finding.probabilities
        else None,
        legend=json.loads(finding.legend_json, parse_float=str, parse_int=str)
        if finding and finding.legend_json
        else None,
        failure=failure,
        disclaimer=J4_DISCLAIMER if request.question_kind == "J4" else None,
    )


def _absent_diagnostics(connection, records, evaluation_ids, current, diagnostics):
    # A supported saved run has already rebuilt and matched the exact request
    # from this subject in the same SQLite snapshot. Only unresolved subjects
    # need another source read to establish whether an assessment is absent.
    corroborated = {
        (entry.question_kind, entry.subject_event_id)
        for entry in diagnostics
        if entry.support == "SUPPORTED" and entry.evaluation_id is not None
    }
    result = []
    for identifier, (view, record) in records.items():
        if view.support != "SUPPORTED":
            continue
        request = None
        kind = None
        if (
            view.kind == "CLAIM_REVISION_ADMITTED"
            and record.action.value == "SEMANTIC_RESPONSE"
        ):
            kind = "J4"
        elif (
            view.kind == "J2_OUTCOME_APPLICATION_RECORDED"
            and view.outcome == "APPLIED"
            and record.failure is None
        ):
            kind = "J3"
        elif view.kind == "FINAL_PROCESSING_RECORDED" and view.outcome in (
            "PROCESSABLE",
            "POLICY_RESTRICTION",
        ):
            kind = "J3"
        if kind is None or (kind, identifier) in corroborated:
            continue
        try:
            request = (
                build_j4_request(connection, response_admission_event_id=identifier)
                if kind == "J4"
                else build_j3_request(
                    connection,
                    outcome_kind="FINAL_PROCESSING"
                    if view.kind == "FINAL_PROCESSING_RECORDED"
                    else "J2_APPLICATION",
                    outcome_event_id=identifier,
                )
            )
        except _UNSUPPORTED:
            # The subject is known, but unsupported source evidence cannot
            # attest a diagnostic request or establish its absence as a fact.
            result.append(
                DiagnosticHistoryView(
                    evaluation_id=None,
                    question_kind=kind,
                    support="UNSUPPORTED",
                    completion="UNSUPPORTED",
                    display_status="UNSUPPORTED",
                    subject_event_id=identifier,
                    disclaimer=J4_DISCLAIMER if kind == "J4" else None,
                )
            )
            continue
        if request is not None and request.evaluation_id not in evaluation_ids:
            result.append(
                DiagnosticHistoryView(
                    evaluation_id=None,
                    question_kind=request.question_kind,
                    support="SUPPORTED",
                    completion="ABSENT",
                    display_status="ABSENT",
                    subject_event_id=identifier,
                    anchor=_anchor(request.anchor),
                    attribution=_attribution(request.anchor, current),
                    provenance=asdict(request.provenance),
                    evidence=asdict(request.evidence),
                    earlier_evidence=asdict(request.earlier_evidence)
                    if request.earlier_evidence
                    else None,
                    model_version=request.model_version,
                    question_revision=request.question_revision,
                    interpreter_revision=request.interpretation_revision,
                    disclaimer=J4_DISCLAIMER if request.question_kind == "J4" else None,
                )
            )
    return result


def history(connection, *, claim_id):
    if not connection.in_transaction:
        raise ValueError("History projection requires a caller-owned snapshot.")
    row = get_claim(connection, claim_id)
    if row is None:
        raise LookupError("Claim does not exist.")
    summary = api_reads.claim_summary(row)
    current = summary.anchor.to_domain()
    revisions = list_claim_revisions(connection, claim_id)
    events = list_claim_events(connection, claim_id)
    records, operations = {}, []
    for event in events:
        view, record = _operation(connection, event, current, revisions)
        if view is not None:
            records[view.operation_id] = (view, record)
            operations.append(view)
    revision_views = []
    for revision in revisions:
        support, capture = "SUPPORTED", None
        envelope = _strict_json(revision["raw_evidence_json"])
        if (
            type(envelope) is not dict
            or envelope.get("format") != "raw-evidence"
            or type(envelope.get("version")) is not int
        ):
            raise ValueError("Malformed submitted capture envelope.")
        if envelope["version"] != 1:
            support = "UNSUPPORTED"
        else:
            capture = _strict_json(revision["raw_evidence_json"])
            if _capture(revision["raw_evidence_json"]):
                support = "PARTIAL"
        operation = next(
            (
                op
                for op in operations
                if op.attempted_revision_id == revision["revision_id"]
                or (
                    op.kind.startswith("INITIAL_")
                    and op.after is not None
                    and op.after.revision_id == revision["revision_id"]
                )
            ),
            None,
        )
        revision_views.append(
            RevisionHistoryView(
                revision_id=revision["revision_id"],
                evidence_version=revision["evidence_version"],
                submitted_at=revision["submitted_at"],
                action=revision["action_kind"],
                disposition=revision["disposition"],
                capture_support=support,
                capture=capture,
                invoice_date=revision["invoice_date"],
                reimbursement_category=revision["reimbursement_category"],
                invoice_item_amount=api_reads._money(revision["invoice_item_amount"])
                if revision["invoice_item_amount"] is not None
                else None,
                requested_reimbursement=api_reads._money(
                    revision["requested_reimbursement"]
                )
                if revision["requested_reimbursement"] is not None
                else None,
                operation_id=operation.operation_id if operation else None,
                validation_issues=operation.validation_issues if operation else [],
            )
        )
    evaluations = list_claim_evaluations(connection, claim_id)
    diagnostics = [
        _diagnostic(connection, evaluation)
        for evaluation in evaluations
        if evaluation["question_kind"] in ("J3", "J4")
    ]
    diagnostics += _absent_diagnostics(
        connection,
        records,
        {evaluation["evaluation_id"] for evaluation in evaluations},
        current,
        diagnostics,
    )
    diagnostic_index = {
        entry.evaluation_id: entry
        for entry in diagnostics
        if entry.evaluation_id is not None
    }
    event_sources = {
        identifier: op
        for op in operations
        if op.support == "SUPPORTED"
        for identifier in op.context_event_ids
    }
    for view, record in records.values():
        question = getattr(record, "issued_question", None)
        if question is not None:
            event_sources[question.event_id] = view
        storage = getattr(record, "initial_storage_event_id", None)
        if storage is not None:
            event_sources[storage] = view
    event_sources.update({op.operation_id: op for op in operations})
    return ClaimHistoryView(
        claim_id=claim_id,
        current_anchor=summary.anchor,
        revisions=revision_views,
        events=[
            EventHistoryView(
                event_id=event["event_id"],
                kind=event["event_kind"],
                occurred_at=event["occurred_at"],
                revision_id=event["revision_id"],
                evidence_version=event["evidence_version"],
                evaluation_id=event["evaluation_id"],
                from_status=event["from_status"],
                to_status=event["to_status"],
                support=event_sources[event["event_id"]].support
                if event["event_id"] in event_sources
                else "UNSUPPORTED",
                operation_id=event_sources[event["event_id"]].operation_id
                if event["event_id"] in event_sources
                else None,
            )
            for event in events
        ],
        operations=operations,
        evaluations=[
            _evaluation(connection, evaluation, current, operations, diagnostic_index)
            for evaluation in evaluations
        ],
        diagnostics=diagnostics,
    )


def decision_details(connection, *, claim_id):
    projected = history(connection, claim_id=claim_id)
    summary = api_reads.claim_summary(get_claim(connection, claim_id))
    producer = select_current_producer(projected.operations, projected.current_anchor)
    context = read_current_revision_context(connection, claim_id=claim_id)
    semantic_id = (
        context.context.last_semantic_decision_event_id if context.context else None
    )
    semantic = [
        op
        for op in projected.operations
        if semantic_id is not None and semantic_id in op.context_event_ids
    ]
    if len(semantic) > 1:
        raise ValueError("Multiple retained semantic sources.")
    return DecisionDetailsView(
        claim_id=claim_id,
        current_anchor=projected.current_anchor,
        current_reason_code=summary.reason_code,
        message=producer_message(producer, summary.reason_code) or summary.message,
        benefits_team_guidance=summary.benefits_team_guidance,
        current_state_support="SUPPORTED" if producer else "UNSUPPORTED",
        current_state_event_id=producer.operation_id if producer else None,
        current_state_producer=producer,
        current_decision=producer
        if producer is not None and producer.is_decision
        else None,
        retained_semantic_reference=semantic[0] if semantic else None,
        operations=projected.operations,
        evaluations=projected.evaluations,
        diagnostics=projected.diagnostics,
    )
