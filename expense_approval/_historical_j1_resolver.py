"""Integrated historical findings; no execution or lifecycle authority."""

import sqlite3
from fractions import Fraction

from expense_approval import semantic_requests
from expense_approval._historical_j1_reader import (
    _J1Attempt,
    _J1HistorySnapshot,
    _read_history,
)
from expense_approval._historical_j1_selection import (
    _J1Candidate,
    _J1Continuity,
    _select_candidate,
)
from expense_approval.historical_j1 import (
    _RESOLVED,
    _UNSUPPORTED,
    J1HistoryOutcome,
    J1HistoryReason,
    J1HistoryResolution,
    MalformedHistoricalJ1History,
)
from expense_approval.semantic_requests import ConstructedRequest, EvidenceAnchor
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
    _settings_threshold,
    interpret_semantic_response,
)
from expense_approval.settings import Settings


def _compatible_request(attempt: _J1Attempt) -> ConstructedRequest | None:
    snapshot = attempt.snapshot
    if snapshot is None:
        return None
    semantic_requests._validate_j1_definition()
    if (
        snapshot.model_version != semantic_requests._MODEL_VERSION
        or snapshot.question_revision != semantic_requests._J1_QUESTION_REVISION
    ):
        return None
    # Recognized claims to the fixed profile must preserve every definition,
    # including order. Validate across the entire scoped inventory, so an older
    # or discontinuous contradictory record cannot be hidden by another result.
    if (
        snapshot.question_name != semantic_requests._J1_QUESTION_NAME
        or snapshot.instructions != semantic_requests._J1_INSTRUCTIONS
        or snapshot.criteria != semantic_requests._J1_CRITERIA
    ):
        raise MalformedHistoricalJ1History(
            "Recognized J1 profile contradicts its fixed definition."
        )
    return ConstructedRequest(
        anchor=attempt.source_anchor,
        selected_category=snapshot.selected_category,
        question_kind="J1",
        question_revision=snapshot.question_revision,
        model_version=snapshot.model_version,
        question_name=snapshot.question_name,
        instructions=snapshot.instructions,
        state=(("invoice_item_name", snapshot.item_name),),
        criteria=snapshot.criteria,
    )


def _resolution(
    history: _J1HistorySnapshot,
    thresholds: tuple[Fraction, Fraction],
    reason: J1HistoryReason,
    candidate: _J1Candidate | None = None,
    interpreted: InterpretedChoice | None = None,
) -> J1HistoryResolution:
    reusable = interpreted is not None and interpreted.reliability.reliable
    return J1HistoryResolution(
        target_anchor=history.target_anchor,
        min_confidence=thresholds[0],
        min_probability_margin=thresholds[1],
        outcome=J1HistoryOutcome.UNSUPPORTED_EVIDENCE
        if reason in _UNSUPPORTED
        else J1HistoryOutcome.RESOLVED
        if reason in _RESOLVED
        else J1HistoryOutcome.NO_APPLICABLE_RESULT,
        reason_code=reason,
        selected_evaluation_id=candidate.attempt.evaluation_id if candidate else None,
        source_anchor=candidate.attempt.source_anchor if candidate else None,
        evidence_interval=candidate.evidence_interval if candidate else (),
        interpreted_result=interpreted,
        historically_applicable=interpreted is not None,
        reuse_eligible=reusable,
        satisfies_j2_prerequisite=reusable
        and interpreted.covered_category is not None
        and interpreted.matches_selected_category,
    )


def _resolve_historical_j1(
    connection: sqlite3.Connection, *, target: EvidenceAnchor, settings: Settings
) -> J1HistoryResolution:
    if type(settings) is not Settings:
        raise TypeError("Settings must be a Settings instance.")
    thresholds = (
        _settings_threshold(settings.jev_min_confidence, "jev_min_confidence"),
        _settings_threshold(
            settings.jev_min_probability_margin, "jev_min_probability_margin"
        ),
    )
    history = _read_history(connection, target=target)
    requests = {
        attempt.evaluation_id: _compatible_request(attempt)
        for attempt in history.attempts
    }
    selection = _select_candidate(history)
    if not history.target_evidence.supported:
        return _resolution(
            history, thresholds, J1HistoryReason.TARGET_EVIDENCE_UNSUPPORTED
        )
    candidate = selection.selected
    if candidate is None:
        return _resolution(
            history,
            thresholds,
            J1HistoryReason.NO_CONTINUOUS_CANDIDATE
            if history.attempts
            else J1HistoryReason.NO_CANDIDATE,
        )
    attempt = candidate.attempt
    request = requests[attempt.evaluation_id]
    if attempt.snapshot is None:
        reason = J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED
    elif candidate.continuity is _J1Continuity.UNPROVEN:
        reason = J1HistoryReason.CONTINUITY_UNPROVABLE
    elif request is None:
        reason = J1HistoryReason.INCOMPATIBLE_PROFILE
    elif attempt.source_anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
        reason = J1HistoryReason.INELIGIBLE_SOURCE_STATE
    elif attempt.write_disposition == "DIAGNOSTIC":
        reason = J1HistoryReason.INELIGIBLE_DISPOSITION
    elif attempt.write_disposition == "STALE":
        reason = J1HistoryReason.SELECTED_STALE
    elif attempt.completed_at is None:
        reason = J1HistoryReason.SELECTED_PENDING
    elif attempt.failure_code is not None:
        reason = J1HistoryReason.SELECTED_TECHNICAL_FAILURE
    else:
        # Only controlled interpreter errors become outcomes. Unexpected SQLite,
        # resource, definition or internal failures propagate unchanged.
        try:
            interpreted = interpret_semantic_response(
                request=request, response_json=attempt.response_json, settings=settings
            )
        except ResponseInterpretationError as error:
            reason = J1HistoryReason(error.reason)
        else:
            reason = (
                J1HistoryReason.UNRELIABLE
                if not interpreted.reliability.reliable
                else J1HistoryReason.RELIABLE_NON_COVERED
                if interpreted.covered_category is None
                else J1HistoryReason.RELIABLE_CATEGORY_MATCH
                if interpreted.matches_selected_category
                else J1HistoryReason.RELIABLE_CATEGORY_MISMATCH
            )
            return _resolution(history, thresholds, reason, candidate, interpreted)
    return _resolution(history, thresholds, reason, candidate)
