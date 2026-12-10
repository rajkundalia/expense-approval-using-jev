"""Current normal/recovery authority; no transaction ownership or persistence."""

from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval._j2_application_history import (
    _candidate_population,
    _discover_candidates,
)
from expense_approval._j2_application_origin import require_semantic_lineage
from expense_approval._semantic_prerequisite_eligibility import _reconstruct_candidate
from expense_approval._semantic_prerequisite_reader import _read_prerequisite_snapshot
from expense_approval.historical_j1 import J1HistoryOutcome, resolve_historical_j1
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_execution import read_execution_provenance
from expense_approval.semantic_requests import UnsupportedClaimEvidence
from expense_approval.settings import Settings


def _source_inventory(connection, handoff):
    try:
        selected = _discover_candidates(connection, target=handoff.command.target)
    except (j2.UnsupportedJ2ApplicationHistory, UnsupportedClaimEvidence):
        return app.CandidateInventory(
            handoff.command.target,
            "SOURCE_ANCHOR",
            app.PopulationPresence.UNESTABLISHED,
            j2.ObservationSupport.UNSUPPORTED,
            app.SelectionSupport.UNSUPPORTED,
            (),
        )
    return app.CandidateInventory(
        selected.target,
        "SOURCE_ANCHOR",
        app.PopulationPresence.PRESENT,
        j2.ObservationSupport.SUPPORTED,
        app.SelectionSupport.ESTABLISHED,
        selected.candidates,
        selected.selected_evaluation_id,
    )


def _current_authority(connection, command, handoff):
    snapshot = _read_prerequisite_snapshot(connection, target=command.target)
    _reconstruct_candidate(snapshot.current)
    context = snapshot.context
    observation = (
        j2.ContextObservation(
            j2.ObservationSupport.SUPPORTED, context.event_id, context.context
        )
        if context
        else j2.ContextObservation(
            j2.ObservationSupport.ABSENT
            if snapshot.context_reason is None
            else j2.ObservationSupport.UNSUPPORTED
        )
    )
    # Historical source proof was already corroborated, not renewed here.
    saved_j1 = handoff.assessment.saved_j1_evaluation_id
    admission_id = snapshot.admission.event_id if snapshot.admission else None
    blocker = None
    if (
        snapshot.admission is None
        or snapshot.admission_reason is not None
        or snapshot.evidence_reason is not None
    ):
        blocker = "CURRENT_EVIDENCE_UNSUPPORTED"
    elif snapshot.context_reason is not None:
        blocker = "CONTEXT_UNPROVEN"
    elif snapshot.current.question_event_id is not None or (
        context and context.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
    ):
        blocker = "EMPLOYEE_ACTION_REQUIRED"
    elif context and context.context.mode is not ContextMode.AWAITING_EVALUATION:
        blocker = "NO_PROCESSING_AUTHORITY"
    elif observation != handoff.context_after:
        blocker = "NO_PROCESSING_AUTHORITY"
    if blocker is None:
        try:
            require_semantic_lineage(connection, context.context if context else None)
        except UnsupportedClaimEvidence:
            blocker = "CONTEXT_UNPROVEN"
    assessment = (
        app.FinalAuthorityAssessment(
            j2.ObservationSupport.UNSUPPORTED, blocker, admission_id, saved_j1, None
        )
        if blocker
        else None
    )
    return assessment, observation, snapshot


def _result_inventory(connection, handoff):
    candidates, members, unsupported = _candidate_population(
        connection, target=handoff.after.anchor
    )
    return app.CandidateInventory(
        handoff.after.anchor,
        "RESULT_ANCHOR",
        app.PopulationPresence.PRESENT
        if members
        else (
            app.PopulationPresence.UNESTABLISHED
            if unsupported
            else app.PopulationPresence.ABSENT
        ),
        j2.ObservationSupport.UNSUPPORTED
        if unsupported
        else j2.ObservationSupport.SUPPORTED,
        app.SelectionSupport.NOT_REQUIRED
        if members or not unsupported
        else app.SelectionSupport.UNSUPPORTED,
        candidates,
        member_evaluation_ids=members,
    )


def _assess(connection, command, handoff, snapshot):
    """Renew semantics only after current local authority and arbitration pass."""
    execution = read_execution_provenance(
        connection, evaluation_id=handoff.command.evaluation_id
    )
    saved_j1 = execution.admission.selected_j1_evaluation_id
    admitted = execution.admission.assessment
    blocker = None
    resolution = None
    if (command.min_confidence, command.min_probability_margin) != (
        admitted.min_confidence,
        admitted.min_probability_margin,
    ):
        blocker = "THRESHOLDS_CHANGED"
    else:
        settings = Settings(
            jev_min_confidence=float(command.min_confidence),
            jev_min_probability_margin=float(command.min_probability_margin),
        )
        resolution = resolve_historical_j1(
            connection, target=command.target, settings=settings
        )
        if resolution.outcome is J1HistoryOutcome.UNSUPPORTED_EVIDENCE:
            blocker = "J1_PREREQUISITE_UNSUPPORTED"
        elif resolution.selected_evaluation_id != saved_j1:
            blocker = "J1_SELECTION_CHANGED"
        elif not resolution.satisfies_j2_prerequisite:
            blocker = "J1_PREREQUISITE_NOT_SATISFIED"
    return app.FinalAuthorityAssessment(
        j2.ObservationSupport.UNSUPPORTED
        if blocker
        else j2.ObservationSupport.SUPPORTED,
        blocker,
        snapshot.admission.event_id,
        saved_j1,
        resolution,
    )
