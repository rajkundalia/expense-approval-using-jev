"""HTTP command transport; application services own policy and commit boundaries."""

import json
from dataclasses import asdict

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from expense_approval import api_reads
from expense_approval import claim_orchestration as orchestration
from expense_approval.api_allowance import restriction_message
from expense_approval.api_models import (
    AnchorView,
    CancellationCommand,
    CommandResponse,
    CommandResultView,
    ErrorInfo,
    ErrorResponse,
    InabilityCommand,
    InitialCommand,
    ProgressionView,
    RevisionCommand,
    StageResultView,
    TargetedPlan,
    TechnicalRetryCommand,
)
from expense_approval.claim_changes import OperationIdConflict, cancel_claim
from expense_approval.claim_store import get_claim
from expense_approval.database import connect_database, write_transaction
from expense_approval.diagnostic_requests import build_j3_request
from expense_approval.diagnostic_runtime import DiagnosticConflict
from expense_approval.employee_actions import (
    ComponentInabilityConflict,
    report_component_inability,
)
from expense_approval.evaluation_store import EvaluationConflict, get_evaluation
from expense_approval.final_processing import (
    FinalProcessingConflict,
    read_final_processing,
)
from expense_approval.initial_admission import admit_initial_claim
from expense_approval.j1_application import J1ApplicationConflict, read_j1_application
from expense_approval.j2_application import J2ApplicationConflict, read_j2_application
from expense_approval.pre_execution_allowance import (
    PreExecutionRestrictionConflict,
    read_pre_execution_restriction,
)
from expense_approval.revision_admission import RevisionAction, admit_claim_revision
from expense_approval.semantic_execution import (
    ExecutionAdmissionConflict,
    ExecutionCaptureConflict,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_provider import (
    ProviderConfigurationError,
    require_provider_credentials,
)
from expense_approval.semantic_requests import EvidenceAnchor

IDENTITY_CONFLICTS = (
    OperationIdConflict,
    ComponentInabilityConflict,
    EvaluationConflict,
    FinalProcessingConflict,
    J1ApplicationConflict,
    J2ApplicationConflict,
    PreExecutionRestrictionConflict,
    ExecutionAdmissionConflict,
    ExecutionCaptureConflict,
    DiagnosticConflict,
)
CONFIGURATION_ISSUE = ErrorInfo(
    code="PROVIDER_CONFIGURATION_REQUIRED",
    message="Provider credentials are required for remote evaluation.",
)


def _anchor(value):
    return AnchorView(**asdict(value)) if value is not None else None


def _event_exists(connection, identifier):
    return (
        connection.execute(
            "SELECT 1 FROM claim_events WHERE event_id=?", (identifier,)
        ).fetchone()
        is not None
    )


def _require_claim(connection, claim_id):
    if get_claim(connection, claim_id) is None:
        raise HTTPException(404)


def _reference(connection, target, *, observed_evidence_version):
    """Bind redundant revision identity at the operation's recorded observation.

    Public revision/cancellation operations guard status and both versions. The
    extra revision assertion must agree with an association that existed when
    the operation was observed. A future version is rejected/audited as STALE by
    those services, even if that version has since been created before replay.
    Run inside their caller-owned transaction, after the real result, so a
    contradictory known association rolls back provisional writes. Inability
    already guards and persists the complete anchor; it needs no extra check.
    """
    if target.evidence_version > observed_evidence_version:
        return
    row = connection.execute(
        "SELECT revision_id FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
        (target.claim_id, target.evidence_version),
    ).fetchone()
    if row is None or row[0] != target.revision_id:
        raise OperationIdConflict("Target evidence reference does not match.")


def _initial_anchor(result):
    if result.claim_id is None:
        return None
    return EvidenceAnchor(
        result.claim_id,
        result.revision_id,
        result.evidence_version_after,
        result.status_after,
        result.state_version_after,
    )


def _admission_view(result, initial):
    return CommandResultView(
        operation_id=result.operation_id,
        outcome=result.outcome.value,
        reason_code=result.reason_code.value,
        event_id=result.event_id,
        anchor=_anchor(_initial_anchor(result) if initial else result.after.anchor),
        attempted_revision_id=None if initial else result.attempted_revision_id,
        validation_issues=[asdict(issue) for issue in result.validation_issues],
        allowance_restriction_message=restriction_message(result),
    )


def _record_view(record):
    return CommandResultView(
        operation_id=record.command.operation_id,
        event_id=record.command.operation_id,
        outcome=record.outcome.value,
        reason_code=record.reason,
        anchor=_anchor(record.after.anchor),
        allowance_restriction_message=restriction_message(record),
    )


def _saved_plan(connection, command, runtime, *, validate=True):
    """Corroborate the entire occupied plan, then project typed saved outcomes.

    Reuses the engine's existing identity/chain validation. This is a read only
    observation, never permission to resume captures or handoffs.
    """
    target = command.target.to_domain()
    retry = (
        orchestration.RetrySelection(**command.retry.model_dump())
        if isinstance(command, TechnicalRetryCommand)
        else None
    )
    plan = command.plan.to_domain()
    if validate:
        orchestration._plan_history(connection, target, plan, runtime.settings, retry)
    stages, records = [], []
    for kind, ids, reader in (
        ("J1", plan.j1, read_j1_application),
        ("J2", plan.j2, read_j2_application),
    ):
        application = (
            reader(connection, operation_id=ids.application_operation_id)
            if _event_exists(connection, ids.application_operation_id)
            else None
        )
        lookup = (
            read_execution_provenance(connection, evaluation_id=ids.evaluation_id)
            if get_evaluation(connection, ids.evaluation_id) is not None
            else None
        )
        if lookup is not None and lookup.admission is not None:
            stages.append(
                StageResultView(
                    question_kind=kind,
                    evaluation_id=ids.evaluation_id,
                    completion="CAPTURED"
                    if lookup.capture is not None
                    else "INCOMPLETE",
                    application_outcome=application.outcome.value
                    if application
                    else None,
                    reason_code=application.reason if application else None,
                    event_id=application.command.operation_id if application else None,
                    anchor=_anchor(application.after.anchor) if application else None,
                )
            )
        if application is not None:
            records.append(application)
        if _event_exists(connection, ids.allowance_restriction_operation_id):
            records.append(
                read_pre_execution_restriction(
                    connection,
                    operation_id=ids.allowance_restriction_operation_id,
                )
            )
    if _event_exists(connection, plan.final_operation_id):
        records.append(
            read_final_processing(connection, operation_id=plan.final_operation_id)
        )
    return stages, records


def _record_stop(record):
    outcome = record.outcome.value
    if outcome in ("STALE", "SUPERSEDED", "BLOCKED", "NOT_REQUIRED"):
        return outcome if outcome != "NOT_REQUIRED" else "BLOCKED"
    if outcome == "HANDOFF":
        return "INCOMPLETE_ATTEMPT"
    if getattr(record, "failure", None) is not None:
        return "TECHNICAL_FAILURE"
    return "EMPLOYEE_ACTION" if record.after.anchor.status == "NEED_INFO" else "DECIDED"


def _progression(connection, command, runtime, result=None, configuration=False):
    if result is not None and result.history is None:
        # Fresh typed results already contain the committed records. Avoid
        # rereading their full dependency graphs merely to format a receipt.
        stages, records = [], []
        for stage in result.stages:
            record = stage.application.record if stage.application else None
            admission = stage.attempt.admission_result.admission
            if admission is not None:
                stages.append(
                    StageResultView(
                        question_kind=stage.question_kind,
                        evaluation_id=admission.evaluation_id,
                        completion="CAPTURED"
                        if stage.attempt.capture
                        else "INCOMPLETE",
                        application_outcome=record.outcome.value if record else None,
                        reason_code=record.reason if record else None,
                        event_id=record.command.operation_id if record else None,
                        anchor=_anchor(record.after.anchor) if record else None,
                    )
                )
            if record is not None:
                records.append(record)
        for extra in (result.restriction, result.finalization):
            if extra is not None and extra.record is not None:
                records.append(extra.record)
    else:
        # The orchestration call (or configuration fallback) has just checked
        # every occupied slot against this exact command.
        stages, records = _saved_plan(connection, command, runtime, validate=False)
    last = records[-1] if records else None
    stop = _record_stop(last) if last else "INCOMPLETE_ATTEMPT"
    if result is not None and result.stop.value != "HISTORICAL_REPLAY":
        stop = result.stop.value
    view = ProgressionView(
        stop=stop,
        reason_code=result.reason if result is not None else last.reason,
        target=command.target,
        stages=stages,
        recorded_outcome=_record_view(last) if last else None,
        diagnostic_configuration_issue=CONFIGURATION_ISSUE if configuration else None,
    )
    return view


def _qualifying_committed_outcome(connection, command, runtime):
    """Only this command's successful J2/final decision can absorb J3 config loss."""
    _, records = _saved_plan(connection, command, runtime)
    plan = command.plan.to_domain()
    for record in reversed(records):
        event_id = record.command.operation_id
        if event_id == plan.final_operation_id and record.outcome.value in (
            "PROCESSABLE",
            "POLICY_RESTRICTION",
        ):
            kind = "FINAL_PROCESSING"
        elif (
            event_id == plan.j2.application_operation_id
            and record.outcome.value == "APPLIED"
            and record.failure is None
            and record.reason
            in (
                "J2_UNCLEAR",
                "J2_UNRELIABLE",
                "J2_INCONSISTENT",
                "J2_SEMANTIC_LIMIT_REACHED",
                "J2_UNRELATED",
            )
        ):
            kind = "J2_APPLICATION"
        else:
            continue
        request = build_j3_request(
            connection, outcome_kind=kind, outcome_event_id=event_id
        )
        source = read_execution_provenance(
            connection, evaluation_id=request.provenance.j2_evaluation_id
        )
        if (
            source.admission is not None
            and source.admission.evaluation_run_id == plan.evaluation_run_id
            and source.admission.assessment.admission.event_id
            == command.admission_operation_id
            and orchestration._historical_admission_matches(
                connection, command.admission_operation_id, command.target.to_domain()
            )
        ):
            return True
    return False


def _execute_command(runtime, command, kind, claim_id=None):
    """Run entirely in one worker; providers always run outside admission TX."""
    with connect_database(runtime.database_path) as connection:
        initial = kind == "initial"
        if not initial:
            if command.target.claim_id != claim_id:
                raise OperationIdConflict("Path and target claim differ.")
            with write_transaction(connection):
                _require_claim(connection, claim_id)
        result = None
        progress = None
        config_error = None
        if kind in ("initial", "revision"):
            with write_transaction(connection):
                if initial:
                    result = admit_initial_claim(
                        connection,
                        operation_id=command.admission_operation_id,
                        raw_input=command.raw_input,
                        submitted_at=runtime.clock(),
                    )
                else:
                    target = command.target
                    result = admit_claim_revision(
                        connection,
                        operation_id=command.admission_operation_id,
                        claim_id=claim_id,
                        action=command.action,
                        expected_status=target.status,
                        expected_evidence_version=target.evidence_version,
                        expected_state_version=target.state_version,
                        context_event_id=command.context_event_id,
                        raw_input=command.raw_input,
                        occurred_at=runtime.clock(),
                        resolves_inability_operation_id=command.resolves_inability_operation_id,
                    )
                    _reference(
                        connection,
                        target,
                        observed_evidence_version=result.before.anchor.evidence_version,
                    )
                if not result.replayed and result.outcome.value == "ADMITTED":
                    if initial or command.action is RevisionAction.SEMANTIC_RESPONSE:
                        require_provider_credentials(runtime.settings)
                    else:
                        assessment = assess_semantic_prerequisites(
                            connection,
                            target=result.after.anchor,
                            question_kind="J1",
                            settings=runtime.settings,
                        )
                        if assessment.outcome is PrerequisiteOutcome.ELIGIBLE:
                            require_provider_credentials(runtime.settings)
            receipt = _admission_view(result, initial)
            claim_id = result.claim_id
            replayed = result.replayed
            status = (
                (201 if initial else 200)
                if result.outcome.value
                in (
                    "ADMITTED",
                    "POLICY_RESTRICTION",
                )
                else 422
                if result.outcome.value == "INVALID"
                else 409
            )
            if not replayed and result.outcome.value == "ADMITTED":
                target = _initial_anchor(result) if initial else result.after.anchor
                # Construct metadata for read-only corroboration at later boundaries.
                progress_command = TargetedPlan(
                    admission_operation_id=command.admission_operation_id,
                    plan=command.plan,
                    target=_anchor(target),
                )
            else:
                progress_command = None
        elif kind == "retry":
            receipt = CommandResultView(
                operation_id=command.admission_operation_id,
                outcome="TECHNICAL_RETRY",
                reason_code="EXPLICIT_NAMED_RETRY",
                anchor=command.target,
            )
            progress_command = command
            replayed, status = False, 200
        else:
            with write_transaction(connection):
                if kind == "inability":
                    result = report_component_inability(
                        connection,
                        operation_id=command.operation_id,
                        target=command.target.to_domain(),
                        context_event_id=command.context_event_id,
                        kind=command.kind,
                        occurred_at=runtime.clock(),
                    )
                    receipt = _record_view(result.record)
                else:
                    target = command.target
                    result = cancel_claim(
                        connection,
                        claim_id=claim_id,
                        operation_id=command.operation_id,
                        expected_status=target.status,
                        expected_evidence_version=target.evidence_version,
                        expected_state_version=target.state_version,
                        occurred_at=runtime.clock(),
                        cancellation_reason=command.cancellation_reason,
                    )
                    _reference(
                        connection,
                        target,
                        observed_evidence_version=result.evidence_version_after,
                    )
                    receipt = CommandResultView(
                        operation_id=result.operation_id,
                        outcome=result.outcome,
                        reason_code=result.reason_code,
                        event_id=result.event_id,
                        anchor=AnchorView(
                            claim_id=claim_id,
                            revision_id=connection.execute(
                                "SELECT revision_id FROM claim_revisions WHERE claim_id=? AND evidence_version=?",
                                (claim_id, result.evidence_version_after),
                            ).fetchone()[0],
                            evidence_version=result.evidence_version_after,
                            status=result.status_after,
                            state_version=result.state_version_after,
                        ),
                    )
            replayed = result.replayed
            status = (
                200
                if receipt.outcome in ("REFERRED", "ALREADY_REFERRED", "CANCELLED")
                else 409
            )
            progress_command = None
        if progress_command is not None:
            try:
                progress = orchestration.progress_claim(
                    connection,
                    target=progress_command.target.to_domain(),
                    admission_operation_id=command.admission_operation_id,
                    plan=command.plan.to_domain(),
                    settings=runtime.settings,
                    clock=runtime.clock,
                    retry=(
                        orchestration.RetrySelection(**command.retry.model_dump())
                        if kind == "retry"
                        else None
                    ),
                )
            except ProviderConfigurationError:
                with write_transaction(connection):
                    if _qualifying_committed_outcome(
                        connection, progress_command, runtime
                    ):
                        config_error = "diagnostic"
                    else:
                        config_error = "critical"
                if config_error == "critical":
                    status = 503
        with write_transaction(connection):
            progression = None
            if progress is not None or config_error == "diagnostic":
                progression = _progression(
                    connection,
                    progress_command,
                    runtime,
                    progress,
                    configuration=config_error == "diagnostic",
                )
            if kind == "retry" and progression is not None:
                replayed = progress is not None and (
                    progress.history is not None
                    or any(
                        stage.attempt.admission_result.replayed
                        or (
                            stage.application is not None and stage.application.replayed
                        )
                        for stage in progress.stages
                    )
                    or (
                        progress.restriction is not None
                        and progress.restriction.replayed
                    )
                    or (
                        progress.finalization is not None
                        and progress.finalization.kind.value == "EXACT_REPLAY"
                    )
                )
                status = (
                    409
                    if progression.stop in ("STALE", "SUPERSEDED", "BLOCKED")
                    else 200
                )
            current = (
                api_reads.current_claim(
                    connection, claim_id=claim_id, settings=runtime.settings
                )
                if claim_id is not None
                else None
            )
            response = CommandResponse(
                request_operation_id=receipt.operation_id,
                command_result=receipt,
                replayed=replayed,
                progression=progression,
                current_claim=current,
                error=CONFIGURATION_ISSUE if config_error == "critical" else None,
            )
        headers = (
            {"Location": f"/api/claims/{claim_id}"} if initial and status == 201 else {}
        )
        return JSONResponse(
            status_code=status,
            content=response.model_dump(mode="json"),
            headers=headers,
        )


def execute_command(runtime, command, kind, claim_id=None):
    try:
        return _execute_command(runtime, command, kind, claim_id)
    except ProviderConfigurationError:
        # The conditional admission transaction has rolled back and its worker
        # connection has closed. No provisional receipt can be returned as fact.
        # Progression configuration failures are handled separately above.
        with connect_database(runtime.database_path) as connection:
            connection.execute("BEGIN")
            try:
                current = (
                    api_reads.current_claim(
                        connection,
                        claim_id=claim_id,
                        settings=runtime.settings,
                    )
                    if claim_id is not None
                    else None
                )
                response = CommandResponse(
                    request_operation_id=command.admission_operation_id,
                    command_result=None,
                    replayed=False,
                    progression=None,
                    current_claim=current,
                    error=CONFIGURATION_ISSUE,
                )
            finally:
                connection.rollback()
        return JSONResponse(status_code=503, content=response.model_dump(mode="json"))


class InvalidJson(ValueError):
    pass


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidJson()
        result[key] = value
    return result


def _constant(value):
    raise InvalidJson()


def install_command_routes(app):
    """Parse exactly once; do not let framework evidence validation precede audit."""
    for path, model, kind in (
        ("/api/claims", InitialCommand, "initial"),
        ("/api/claims/{claim_id}/revisions", RevisionCommand, "revision"),
        ("/api/claims/{claim_id}/component-inability", InabilityCommand, "inability"),
        ("/api/claims/{claim_id}/cancellations", CancellationCommand, "cancellation"),
        ("/api/claims/{claim_id}/technical-retries", TechnicalRetryCommand, "retry"),
    ):

        def endpoint_for(model, kind):
            async def endpoint(request: Request):
                try:
                    value = json.loads(
                        await request.body(),
                        object_pairs_hook=_pairs,
                        parse_constant=_constant,
                    )
                except (ValueError, UnicodeDecodeError, RecursionError):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": {
                                "code": "INVALID_JSON",
                                "message": "Provide valid JSON without duplicate keys or nonstandard constants.",
                            }
                        },
                    )
                try:
                    command = model.model_validate(value)
                except ValidationError:
                    return JSONResponse(
                        status_code=422,
                        content={
                            "error": {
                                "code": "REQUEST_VALIDATION_FAILED",
                                "message": "Invalid command metadata or raw_input object.",
                            }
                        },
                    )
                if (
                    kind != "initial"
                    and command.target.claim_id != request.path_params["claim_id"]
                ):
                    return JSONResponse(
                        status_code=422,
                        content={
                            "error": {
                                "code": "REQUEST_VALIDATION_FAILED",
                                "message": "The target claim must match the request path.",
                            }
                        },
                    )
                return await run_in_threadpool(
                    execute_command,
                    request.app.state.runtime,
                    command,
                    kind,
                    request.path_params.get("claim_id"),
                )

            return endpoint

        schema = model.model_json_schema()
        definitions = schema.pop("$defs", {})

        def inline(value):
            if isinstance(value, list):
                return [inline(item) for item in value]
            if isinstance(value, dict):
                if "$ref" in value:
                    return inline(definitions[value["$ref"].rsplit("/", 1)[-1]])
                return {key: inline(item) for key, item in value.items()}
            return value

        app.add_api_route(
            path,
            endpoint_for(model, kind),
            methods=["POST"],
            status_code=201 if kind == "initial" else 200,
            name=f"{kind}_command",
            response_model=CommandResponse,
            responses={
                status: {"model": CommandResponse | ErrorResponse}
                for status in (200, 201, 409, 422, 503)
            },
            openapi_extra={
                "parameters": (
                    [
                        {
                            "name": "claim_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ]
                    if kind != "initial"
                    else []
                ),
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": inline(schema)},
                    },
                },
            },
        )
