"""Bounded synchronous claim progression; existing services retain authority.

A plan is one caller-identified request, not a crash-resumable workflow. Reuse
its identifiers when repeating that request. Independently identified requests
are not deduplicated by an orchestration ledger.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from expense_approval import j1_application as j1
from expense_approval import j2_application as j2
from expense_approval import pre_execution_allowance as allowance
from expense_approval._revision_admission_replay import _corroborate_revision_receipt
from expense_approval.clock import utc_now
from expense_approval.database import write_transaction
from expense_approval.diagnostic_requests import build_j3_request, build_j4_request
from expense_approval.diagnostic_runtime import (
    DiagnosticAttemptResult,
    execute_diagnostic_attempt,
)
from expense_approval.evaluation_store import get_evaluation
from expense_approval.final_processing import (
    FinalProcessingRecord,
    FinalProcessingResult,
    FinalReturnKind,
    finalize_claim,
    read_final_processing,
)
from expense_approval.historical_j1 import (
    J1HistoryOutcome,
    J1HistoryReason,
    J1HistoryResolution,
    resolve_historical_j1,
)
from expense_approval.initial_admission import (
    AdmissionOutcome,
    InitialAdmissionResult,
    _corroborate_initial_receipt,
    _one,
    admit_initial_claim,
)
from expense_approval.revision_admission import (
    RevisionAction,
    RevisionOutcome,
    _operation_id,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionConflict,
    ExecutionAdmissionOutcome,
    ExecutionProvenanceLookup,
    ExecutionProvenanceStatus,
    UnsupportedExecutionProvenance,
    read_execution_provenance,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteAnchorConflict,
    PrerequisiteOutcome,
    PrerequisiteReason,
    SemanticPrerequisiteAssessment,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    _validate_identifier,
    _validate_question_kind,
)
from expense_approval.semantic_runtime import (
    SemanticAttemptResult,
    execute_semantic_attempt,
)
from expense_approval.settings import Settings


@dataclass(frozen=True, slots=True)
class StageIdentifiers:
    evaluation_id: str
    application_operation_id: str
    allowance_restriction_operation_id: str

    def __post_init__(self):
        _validate_identifier(self.evaluation_id)
        _operation_id(self.application_operation_id)
        _operation_id(self.allowance_restriction_operation_id)


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    evaluation_run_id: str
    j1: StageIdentifiers
    j2: StageIdentifiers
    final_operation_id: str

    def __post_init__(self):
        _validate_identifier(self.evaluation_run_id)
        j1._exact(self.j1, StageIdentifiers)
        j1._exact(self.j2, StageIdentifiers)
        _operation_id(self.final_operation_id)
        if len(set(self.stage_ids)) != len(self.stage_ids):
            raise ValueError("Plan stage identifiers must be distinct.")

    @property
    def stage_ids(self):
        return (
            self.j1.evaluation_id,
            self.j1.application_operation_id,
            self.j1.allowance_restriction_operation_id,
            self.j2.evaluation_id,
            self.j2.application_operation_id,
            self.j2.allowance_restriction_operation_id,
            self.final_operation_id,
        )


@dataclass(frozen=True, slots=True)
class RetrySelection:
    """One explicitly selected failed question; never an automatic retry policy."""

    question_kind: str
    failed_evaluation_id: str

    def __post_init__(self):
        _validate_question_kind(self.question_kind)
        _validate_identifier(self.failed_evaluation_id)


def _retry_id(retry, kind):
    return (
        retry.failed_evaluation_id
        if retry is not None and retry.question_kind == kind
        else None
    )


class ProgressStop(StrEnum):
    ADMISSION_REJECTED = "ADMISSION_REJECTED"
    EMPLOYEE_ACTION = "EMPLOYEE_ACTION"
    DECIDED = "DECIDED"
    TECHNICAL_FAILURE = "TECHNICAL_FAILURE"
    BLOCKED = "BLOCKED"
    STALE = "STALE"
    SUPERSEDED = "SUPERSEDED"
    HISTORICAL_REPLAY = "HISTORICAL_REPLAY"
    INCOMPLETE_ATTEMPT = "INCOMPLETE_ATTEMPT"


@dataclass(frozen=True, slots=True, repr=False)
class ProgressStageResult:
    question_kind: str
    attempt: SemanticAttemptResult
    application: j1.J1ApplicationResult | j2.J2ApplicationResult | None = None


@dataclass(frozen=True, slots=True, repr=False)
class ClaimProgressResult:
    stop: ProgressStop
    reason: str
    target: EvidenceAnchor | None
    admission: InitialAdmissionResult | None = None
    stages: tuple[ProgressStageResult, ...] = ()
    preflight: SemanticPrerequisiteAssessment | None = None
    historical_j1: J1HistoryResolution | None = None
    restriction: allowance.PreExecutionRestrictionResult | None = None
    finalization: FinalProcessingResult | None = None
    diagnostics: tuple[DiagnosticAttemptResult, ...] = ()
    history: (
        ExecutionProvenanceLookup
        | j1.J1ApplicationRecord
        | j2.J2ApplicationRecord
        | allowance.PreExecutionRestrictionRecord
        | FinalProcessingRecord
        | None
    ) = None


def _validate(connection, admission_operation_id, plan, settings):
    if connection.in_transaction:
        raise ValueError(
            "Claim orchestration owns its transactions; nesting is prohibited."
        )
    if (
        connection.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
        or connection.isolation_level is not None
    ):
        raise ValueError("Use the explicit-transaction connection convention.")
    j1._exact(plan, ExecutionPlan)
    j1._exact(settings, Settings)
    _operation_id(admission_operation_id)
    if admission_operation_id in plan.stage_ids:
        raise ValueError("Admission and stage identifiers must be distinct.")


def _same_source(command, *, target, settings):
    return (
        command.target == target
        and command.min_confidence
        == j1._settings_threshold(settings.jev_min_confidence, "jev_min_confidence")
        and command.min_probability_margin
        == j1._settings_threshold(
            settings.jev_min_probability_margin, "jev_min_probability_margin"
        )
    )


def _plan_history(connection, target, plan, settings, retry):
    """Check every occupied slot; historical handoffs bind downstream anchors.

    Inspect the entire scope before returning a pending execution, or otherwise
    the first record. Unoccupied slots establish no durable plan association.
    """
    first_history = None
    incomplete_history = None
    stage_target = target
    for kind, ids, reader in (
        ("J1", plan.j1, j1.read_j1_application),
        ("J2", plan.j2, j2.read_j2_application),
    ):
        handoff_anchor = None
        if get_evaluation(connection, ids.evaluation_id) is not None:
            history = read_execution_provenance(
                connection, evaluation_id=ids.evaluation_id
            )
            if history.status is ExecutionProvenanceStatus.UNSUPPORTED:
                raise UnsupportedExecutionProvenance(
                    "Plan execution history is unsupported."
                )
            if history.admission is None:
                raise ExecutionAdmissionConflict(
                    "Plan ID belongs to an unattested evaluation."
                )
            a = history.admission
            if (
                a.evaluation_run_id != plan.evaluation_run_id
                or a.assessment.target_anchor != stage_target
                or a.assessment.question_kind != kind
                or a.assessment.retry_evaluation_id != _retry_id(retry, kind)
                or a.assessment.min_confidence
                != j1._settings_threshold(
                    settings.jev_min_confidence, "jev_min_confidence"
                )
                or a.assessment.min_probability_margin
                != j1._settings_threshold(
                    settings.jev_min_probability_margin, "jev_min_probability_margin"
                )
            ):
                raise ExecutionAdmissionConflict(
                    "Plan evaluation ID identifies another command."
                )
            if first_history is None:
                first_history = history
            if history.status is ExecutionProvenanceStatus.ADMITTED_ONLY:
                incomplete_history = history
        if _one(
            connection,
            "SELECT event_id FROM claim_events WHERE event_id=?",
            (ids.application_operation_id,),
        ):
            record = reader(connection, operation_id=ids.application_operation_id)
            if (
                not _same_source(record.command, target=stage_target, settings=settings)
                or record.command.evaluation_id != ids.evaluation_id
            ):
                conflict = (
                    j1.J1ApplicationConflict
                    if kind == "J1"
                    else j2.J2ApplicationConflict
                )
                raise conflict("Plan application ID identifies another command.")
            if first_history is None:
                first_history = record
            if record.outcome.value == "HANDOFF":
                handoff_anchor = record.recorded_handoff_anchor
        if _one(
            connection,
            "SELECT event_id FROM claim_events WHERE event_id=?",
            (ids.allowance_restriction_operation_id,),
        ):
            record = allowance.read_pre_execution_restriction(
                connection, operation_id=ids.allowance_restriction_operation_id
            )
            if (
                not _same_source(record.command, target=stage_target, settings=settings)
                or record.command.question_kind != kind
                or record.command.retry_evaluation_id != _retry_id(retry, kind)
            ):
                raise allowance.PreExecutionRestrictionConflict(
                    "Plan restriction ID identifies another command."
                )
            if first_history is None:
                first_history = record
        if handoff_anchor is not None:
            stage_target = handoff_anchor
    if _one(
        connection,
        "SELECT event_id FROM claim_events WHERE event_id=?",
        (plan.final_operation_id,),
    ):
        record = read_final_processing(connection, operation_id=plan.final_operation_id)
        if (
            not _same_source(record.command, target=stage_target, settings=settings)
            or record.command.handoff_operation_id != plan.j2.application_operation_id
        ):
            from expense_approval.final_processing import FinalProcessingConflict

            raise FinalProcessingConflict("Plan final ID identifies another command.")
        if first_history is None:
            first_history = record
    return incomplete_history if incomplete_history is not None else first_history


def _historical_admission_matches(connection, operation_id, target):
    """Corroborate accepted evidence ownership without renewing current authority."""
    event = _one(
        connection, "SELECT * FROM claim_events WHERE event_id=?", (operation_id,)
    )
    if event is None:
        return False
    if event["event_kind"] == "INITIAL_CLAIM_ADMITTED":
        admission, _, _ = _corroborate_initial_receipt(connection, event)
        if admission.outcome is not AdmissionOutcome.ADMITTED:
            return False
        source = EvidenceAnchor(
            admission.claim_id,
            admission.revision_id,
            admission.evidence_version_after,
            admission.status_after,
            admission.state_version_after,
        )
    elif event["event_kind"] == "CLAIM_REVISION_ADMITTED":
        _, admission, _ = _corroborate_revision_receipt(connection, event)
        if admission.outcome is not RevisionOutcome.ADMITTED:
            return False
        source = admission.after.anchor
    else:
        return False
    return (
        (source.claim_id, source.revision_id, source.evidence_version)
        == (target.claim_id, target.revision_id, target.evidence_version)
        and source.state_version <= target.state_version
        and (source.state_version != target.state_version or source == target)
    )


def _stop_for_assessment(assessment):
    if assessment.reason_code is PrerequisiteReason.EMPLOYEE_RESPONSE_REQUIRED:
        return ProgressStop.EMPLOYEE_ACTION
    if (
        assessment.reason_code is PrerequisiteReason.NO_EVALUATION_OBLIGATION
        and assessment.context
        and assessment.context.context.state.reason_code == "TECHNICAL_FAILURE"
    ):
        return ProgressStop.TECHNICAL_FAILURE
    if assessment.reason_code in (
        PrerequisiteReason.CURRENT_STATE_INELIGIBLE,
        PrerequisiteReason.NO_EVALUATION_OBLIGATION,
    ):
        return ProgressStop.DECIDED
    return ProgressStop.BLOCKED


def submit_and_progress(
    connection,
    *,
    admission_operation_id,
    raw_input,
    submitted_at,
    plan: ExecutionPlan,
    settings: Settings,
    clock: Callable[[], datetime] = utc_now,
) -> ClaimProgressResult:
    """Commit a new admission before bounded normal progression.

    Initial admission replay returns history only. Rejected unrecorded admission
    retains the existing admission service's fresh-evaluation behavior.
    """
    _validate(connection, admission_operation_id, plan, settings)
    with write_transaction(connection):
        admission = admit_initial_claim(
            connection,
            operation_id=admission_operation_id,
            raw_input=raw_input,
            submitted_at=submitted_at,
        )
    target = (
        None
        if admission.claim_id is None
        else EvidenceAnchor(
            admission.claim_id,
            admission.revision_id,
            admission.evidence_version_after,
            admission.status_after,
            admission.state_version_after,
        )
    )
    if admission.replayed or admission.outcome is not AdmissionOutcome.ADMITTED:
        return ClaimProgressResult(
            ProgressStop.HISTORICAL_REPLAY
            if admission.replayed
            else ProgressStop.ADMISSION_REJECTED,
            admission.reason_code.value,
            target,
            admission=admission,
        )
    result = progress_claim(
        connection,
        target=target,
        admission_operation_id=admission_operation_id,
        plan=plan,
        settings=settings,
        clock=clock,
    )
    return replace(result, admission=admission)


def progress_claim(
    connection,
    *,
    target: EvidenceAnchor,
    admission_operation_id,
    plan: ExecutionPlan,
    settings: Settings,
    clock: Callable[[], datetime] = utc_now,
    retry: RetrySelection | None = None,
) -> ClaimProgressResult:
    """Progress one committed admission; never switch to a newer target.

    Runtime and finalization own their transactions. Application transactions
    commit before handoffs are used. A named retry reevaluates only its selected
    question; successful recovery may continue through newly committed handoffs.
    No historical capture or handoff is resumed.
    """
    _validate(connection, admission_operation_id, plan, settings)
    if retry is not None:
        j1._exact(retry, RetrySelection)
        retry_stage = plan.j1 if retry.question_kind == "J1" else plan.j2
        if retry_stage.evaluation_id == retry.failed_evaluation_id:
            raise ValueError("A technical retry requires a new evaluation ID.")
    j1._exact(target, EvidenceAnchor)
    stages = []
    diagnostics = []
    preflight = historical_j1 = None
    response_request = None

    def result(stop, reason, **extra):
        return ClaimProgressResult(
            stop,
            reason,
            target,
            stages=tuple(stages),
            preflight=preflight,
            historical_j1=historical_j1,
            diagnostics=tuple(diagnostics),
            **extra,
        )

    with write_transaction(connection):
        history = _plan_history(connection, target, plan, settings, retry)
        if history is not None:
            if not _historical_admission_matches(
                connection, admission_operation_id, target
            ):
                return result(ProgressStop.BLOCKED, "ADMISSION_NOT_CORROBORATED")
            incomplete = (
                isinstance(history, ExecutionProvenanceLookup)
                and history.status is ExecutionProvenanceStatus.ADMITTED_ONLY
            )
            return result(
                ProgressStop.INCOMPLETE_ATTEMPT
                if incomplete
                else ProgressStop.HISTORICAL_REPLAY,
                "PLAN_STAGE_ALREADY_RECORDED",
                history=history,
            )
        try:
            preflight = assess_semantic_prerequisites(
                connection,
                target=target,
                question_kind=retry.question_kind if retry else "J1",
                settings=settings,
                retry_evaluation_id=retry.failed_evaluation_id if retry else None,
            )
        except PrerequisiteAnchorConflict:
            return result(ProgressStop.STALE, "CURRENT_ANCHOR_CHANGED")
        if (
            preflight.admission is None
            or preflight.admission.event_id != admission_operation_id
        ):
            return result(ProgressStop.BLOCKED, "ADMISSION_NOT_CORROBORATED")
        if retry is None:
            event = _one(
                connection,
                "SELECT * FROM claim_events WHERE event_id=?",
                (admission_operation_id,),
            )
            if event["event_kind"] == "CLAIM_REVISION_ADMITTED":
                _, admission, _ = _corroborate_revision_receipt(connection, event)
                if (
                    admission.action is RevisionAction.SEMANTIC_RESPONSE
                    and admission.outcome is RevisionOutcome.ADMITTED
                    and admission.after.anchor == target
                ):
                    response_request = build_j4_request(
                        connection, response_admission_event_id=admission_operation_id
                    )
        if preflight.outcome is PrerequisiteOutcome.ELIGIBLE and retry is None:
            historical_j1 = resolve_historical_j1(
                connection, target=target, settings=settings
            )

    def diagnose(request):
        diagnostics.append(
            execute_diagnostic_attempt(
                connection,
                request=request,
                settings=settings,
                started_at=clock(),
                clock=clock,
            )
        )

    def diagnose_outcome(kind, event_id):
        with write_transaction(connection):
            request = build_j3_request(
                connection, outcome_kind=kind, outcome_event_id=event_id
            )
        diagnose(request)

    # Admission is the deterministic validity boundary. Diagnose the response
    # before any critical execution or pre-execution financial restriction.
    if response_request is not None:
        diagnose(response_request)

    def restrict(kind, anchor):
        ids = plan.j1 if kind == "J1" else plan.j2
        restricted = allowance.restrict_pre_execution_allowance(
            connection,
            operation_id=ids.allowance_restriction_operation_id,
            target=anchor,
            question_kind=kind,
            settings=settings,
            occurred_at=clock(),
            retry_evaluation_id=_retry_id(retry, kind),
        )
        record = restricted.record
        stop = (
            ProgressStop.HISTORICAL_REPLAY
            if restricted.replayed
            else ProgressStop.DECIDED
            if record.outcome is allowance.RestrictionOutcome.RESTRICTED
            else ProgressStop.STALE
            if record.outcome is allowance.RestrictionOutcome.STALE
            else ProgressStop.BLOCKED
        )
        return result(stop, record.reason, restriction=restricted)

    if preflight.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED:
        return restrict(retry.question_kind if retry else "J1", target)
    if preflight.outcome is not PrerequisiteOutcome.ELIGIBLE:
        return result(_stop_for_assessment(preflight), preflight.reason_code.value)
    if retry is not None:
        kinds = ("J1", "J2") if retry.question_kind == "J1" else ("J2",)
    elif historical_j1.satisfies_j2_prerequisite:
        kinds = ("J2",)
    elif historical_j1.reason_code in (
        J1HistoryReason.NO_CANDIDATE,
        J1HistoryReason.NO_CONTINUOUS_CANDIDATE,
        J1HistoryReason.INCOMPATIBLE_PROFILE,
    ) or (
        historical_j1.outcome is J1HistoryOutcome.NO_APPLICABLE_RESULT
        and historical_j1.source_anchor is not None
        and historical_j1.source_anchor.evidence_version < target.evidence_version
    ):
        kinds = ("J1", "J2")
    else:
        return result(ProgressStop.BLOCKED, historical_j1.reason_code.value)

    current_target = target
    for kind in kinds:
        ids = plan.j1 if kind == "J1" else plan.j2
        try:
            attempt = execute_semantic_attempt(
                connection,
                evaluation_id=ids.evaluation_id,
                evaluation_run_id=plan.evaluation_run_id,
                target=current_target,
                question_kind=kind,
                settings=settings,
                admitted_at=clock(),
                clock=clock,
                retry_evaluation_id=_retry_id(retry, kind),
            )
        except PrerequisiteAnchorConflict:
            return result(ProgressStop.STALE, "CURRENT_ANCHOR_CHANGED")
        stages.append(ProgressStageResult(kind, attempt))
        admitted = attempt.admission_result
        if admitted.replayed:
            return result(
                ProgressStop.INCOMPLETE_ATTEMPT
                if attempt.capture is None
                else ProgressStop.HISTORICAL_REPLAY,
                "EXECUTION_REPLAY",
            )
        if admitted.outcome is ExecutionAdmissionOutcome.BLOCKED:
            if admitted.assessment.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED:
                return restrict(kind, current_target)
            return result(
                _stop_for_assessment(admitted.assessment), admitted.blocker.value
            )
        if attempt.capture is None:
            return result(ProgressStop.INCOMPLETE_ATTEMPT, "CAPTURE_ABSENT")
        apply = j1.apply_j1_outcome if kind == "J1" else j2.apply_j2_outcome
        with write_transaction(connection):
            applied = apply(
                connection,
                operation_id=ids.application_operation_id,
                evaluation_id=ids.evaluation_id,
                target=current_target,
                settings=settings,
                occurred_at=clock(),
            )
        stages[-1] = ProgressStageResult(kind, attempt, applied)
        record = applied.record
        if applied.replayed:
            return result(ProgressStop.HISTORICAL_REPLAY, record.reason)
        if record.outcome.value != "HANDOFF":
            if (
                kind == "J2"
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
                diagnose_outcome("J2_APPLICATION", record.command.operation_id)
            if record.outcome.value in ("STALE", "SUPERSEDED"):
                stop = ProgressStop(record.outcome.value)
            elif record.outcome.value != "APPLIED":
                stop = ProgressStop.BLOCKED
            elif record.failure is not None:
                stop = ProgressStop.TECHNICAL_FAILURE
            elif record.after.anchor.status == "NEED_INFO":
                stop = ProgressStop.EMPLOYEE_ACTION
            else:
                stop = ProgressStop.DECIDED
            return result(stop, record.reason)
        if applied.next_step_anchor is None:
            return result(ProgressStop.BLOCKED, "NO_NEW_HANDOFF")
        current_target = applied.next_step_anchor
        if kind == "J2":
            final = finalize_claim(
                connection,
                operation_id=plan.final_operation_id,
                handoff_operation_id=ids.application_operation_id,
                target=current_target,
                settings=settings,
                occurred_at=clock(),
            )
            if final.record is None:
                return result(
                    ProgressStop.DECIDED, "EXISTING_PROCESSABLE", finalization=final
                )
            outcome = final.record.outcome.value
            if final.kind is FinalReturnKind.RECORDED and outcome in (
                "PROCESSABLE",
                "POLICY_RESTRICTION",
            ):
                diagnose_outcome("FINAL_PROCESSING", final.record.command.operation_id)
            stop = (
                ProgressStop(outcome)
                if outcome in ("STALE", "SUPERSEDED", "BLOCKED")
                else ProgressStop.DECIDED
            )
            return result(stop, final.record.reason, finalization=final)
    raise RuntimeError("Progression ended without an outcome.")
