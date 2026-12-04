"""Private continuity and selection only; no semantic applicability decision.

Consume the reader's complete caller-snapshot facts. Selection establishes no
profile compatibility, successful interpretation, reliability or execution right.
"""

from dataclasses import dataclass
from datetime import timezone
from enum import StrEnum

from expense_approval._historical_j1_reader import (
    _J1Attempt,
    _J1Evidence,
    _J1HistorySnapshot,
)
from expense_approval.historical_j1 import J1EvidenceReference


class _J1Continuity(StrEnum):
    ESTABLISHED = "ESTABLISHED"
    UNPROVEN = "UNPROVEN"
    EXCLUDED = "EXCLUDED"


_BARRIERS = frozenset(
    {"UNCERTAIN_ITEM_RESPONSE", "RELIABLE_ITEM_RESPONSE", "CATEGORY_RESPONSE"}
)


@dataclass(frozen=True, slots=True, repr=False)
class _J1Candidate:
    attempt: _J1Attempt
    continuity: _J1Continuity
    evidence_interval: tuple[J1EvidenceReference, ...]


@dataclass(frozen=True, slots=True, repr=False)
class _J1Selection:
    history: _J1HistorySnapshot
    candidates: tuple[_J1Candidate, ...]
    selected: _J1Candidate | None


def _assess_continuity(
    attempt: _J1Attempt, interval: tuple[_J1Evidence, ...]
) -> _J1Candidate:
    # All interval records have already undergone reader integrity checks. Scan
    # all available relevant values, even across opaque captures: A/opaque/B
    # demonstrates a change just as A/B/A does. Accepted category projections
    # remain known even when their captured representation is unsupported.
    items = {
        evidence.item_name for evidence in interval if evidence.item_name is not None
    }
    categories = {evidence.selected_category for evidence in interval}
    barrier = any(evidence.action_kind in _BARRIERS for evidence in interval[1:])
    discontinuous = len(items) > 1 or len(categories) > 1 or barrier
    supported = all(evidence.supported for evidence in interval)
    continuity = (
        _J1Continuity.EXCLUDED
        if discontinuous
        else _J1Continuity.ESTABLISHED
        if supported
        else _J1Continuity.UNPROVEN
    )
    return _J1Candidate(
        attempt, continuity, tuple(evidence.reference for evidence in interval)
    )


def _select_candidate(history: _J1HistorySnapshot) -> _J1Selection:
    """Assess every candidate and select once, before inspecting its outcome.

    Only demonstrable discontinuity excludes an attempt. Opaque request snapshots
    and unproven continuity stay in contention; no favorable fallback occurs.
    The reader must first acquire/corroborate the complete inspected scope.
    """
    first_version = history.evidence_interval[0].reference.evidence_version
    candidates = tuple(
        _assess_continuity(
            attempt,
            history.evidence_interval[
                attempt.source_anchor.evidence_version - first_version :
            ],
        )
        for attempt in history.attempts
    )
    eligible = sorted(
        (
            candidate
            for candidate in candidates
            if candidate.continuity is not _J1Continuity.EXCLUDED
        ),
        key=lambda candidate: candidate.attempt.evaluation_id,
    )
    # Stable sorting keeps ascending IDs for equal coordinate/start keys. Use
    # aware UTC datetimes directly, preserving exact microseconds (no float epoch).
    eligible.sort(
        key=lambda candidate: (
            candidate.attempt.source_anchor.evidence_version,
            candidate.attempt.source_anchor.state_version,
            candidate.attempt.started_at.astimezone(timezone.utc),
        ),
        reverse=True,
    )
    return _J1Selection(history, candidates, eligible[0] if eligible else None)
