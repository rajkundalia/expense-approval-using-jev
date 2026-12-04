"""Read-only historical J1 resolution and immutable value contracts.

Construction checks local relationships, never database provenance, admission,
execution permission or outcome-application authority.
"""

import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction

from expense_approval.semantic_requests import EvidenceAnchor, _validate_identifier
from expense_approval.semantic_responses import InterpretedChoice
from expense_approval.settings import Settings


class TargetAnchorConflict(ValueError):
    """The supplied target differs from the caller-snapshot current anchor."""


class MalformedHistoricalJ1History(ValueError):
    """Recognized persisted history is malformed or contradicts required records."""


class J1HistoryOutcome(StrEnum):
    NO_APPLICABLE_RESULT = "NO_APPLICABLE_RESULT"
    UNSUPPORTED_EVIDENCE = "UNSUPPORTED_EVIDENCE"
    RESOLVED = "RESOLVED"


class J1HistoryReason(StrEnum):
    NO_CANDIDATE = "NO_CANDIDATE"
    NO_CONTINUOUS_CANDIDATE = "NO_CONTINUOUS_CANDIDATE"
    TARGET_EVIDENCE_UNSUPPORTED = "TARGET_EVIDENCE_UNSUPPORTED"
    REQUEST_SNAPSHOT_UNSUPPORTED = "REQUEST_SNAPSHOT_UNSUPPORTED"
    CONTINUITY_UNPROVABLE = "CONTINUITY_UNPROVABLE"
    INCOMPATIBLE_PROFILE = "INCOMPATIBLE_PROFILE"
    INELIGIBLE_SOURCE_STATE = "INELIGIBLE_SOURCE_STATE"
    INELIGIBLE_DISPOSITION = "INELIGIBLE_DISPOSITION"
    SELECTED_STALE = "SELECTED_STALE"
    SELECTED_PENDING = "SELECTED_PENDING"
    SELECTED_TECHNICAL_FAILURE = "SELECTED_TECHNICAL_FAILURE"
    MISSING_RESPONSE = "MISSING_RESPONSE"
    INVALID_JSON = "INVALID_JSON"
    DUPLICATE_KEY = "DUPLICATE_KEY"
    INVALID_TEXT_ENCODING = "INVALID_TEXT_ENCODING"
    INVALID_STRUCTURE = "INVALID_STRUCTURE"
    MISSING_FIELD = "MISSING_FIELD"
    INVALID_FIELD_TYPE = "INVALID_FIELD_TYPE"
    ERROR_PAYLOAD = "ERROR_PAYLOAD"
    INVALID_NUMBER = "INVALID_NUMBER"
    INCOMPLETE_DISTRIBUTION = "INCOMPLETE_DISTRIBUTION"
    INVALID_DISTRIBUTION_TOTAL = "INVALID_DISTRIBUTION_TOTAL"
    SELECTED_LABEL_NOT_MAXIMUM = "SELECTED_LABEL_NOT_MAXIMUM"
    QUESTION_SET_MISMATCH = "QUESTION_SET_MISMATCH"
    ANSWER_KIND_UNSUPPORTED = "ANSWER_KIND_UNSUPPORTED"
    LABEL_SET_UNSUPPORTED = "LABEL_SET_UNSUPPORTED"
    MODEL_MISMATCH = "MODEL_MISMATCH"
    NUMBER_REPRESENTATION_UNSUPPORTED = "NUMBER_REPRESENTATION_UNSUPPORTED"
    UNRELIABLE = "UNRELIABLE"
    RELIABLE_CATEGORY_MISMATCH = "RELIABLE_CATEGORY_MISMATCH"
    RELIABLE_NON_COVERED = "RELIABLE_NON_COVERED"
    RELIABLE_CATEGORY_MATCH = "RELIABLE_CATEGORY_MATCH"


_UNSELECTED = frozenset(
    {
        J1HistoryReason.NO_CANDIDATE,
        J1HistoryReason.NO_CONTINUOUS_CANDIDATE,
        J1HistoryReason.TARGET_EVIDENCE_UNSUPPORTED,
    }
)
_UNSUPPORTED = frozenset(
    {
        J1HistoryReason.TARGET_EVIDENCE_UNSUPPORTED,
        J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED,
        J1HistoryReason.CONTINUITY_UNPROVABLE,
        J1HistoryReason.QUESTION_SET_MISMATCH,
        J1HistoryReason.ANSWER_KIND_UNSUPPORTED,
        J1HistoryReason.LABEL_SET_UNSUPPORTED,
        J1HistoryReason.MODEL_MISMATCH,
        J1HistoryReason.NUMBER_REPRESENTATION_UNSUPPORTED,
    }
)
_RESOLVED = frozenset(
    {
        J1HistoryReason.UNRELIABLE,
        J1HistoryReason.RELIABLE_CATEGORY_MISMATCH,
        J1HistoryReason.RELIABLE_NON_COVERED,
        J1HistoryReason.RELIABLE_CATEGORY_MATCH,
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class J1EvidenceReference:
    """Accepted-evidence coordinates; values alone do not prove acceptance."""

    claim_id: str
    revision_id: str
    evidence_version: int

    def __post_init__(self) -> None:
        _validate_identifier(self.claim_id)
        _validate_identifier(self.revision_id)
        if type(self.evidence_version) is not int:
            raise TypeError("Evidence version must be a built-in integer.")
        if self.evidence_version <= 0:
            raise ValueError("Evidence version must be positive.")


@dataclass(frozen=True, slots=True, repr=False)
class J1HistoryResolution:
    """F2 historical-result matrix; no current execution or application authority.

    The interval identifies examined accepted revisions. Its presence does not
    assert that every required captured field was supported. Original source
    status/state coordinates retain the F3 trusted-persistence boundary.
    """

    target_anchor: EvidenceAnchor
    min_confidence: Fraction
    min_probability_margin: Fraction
    outcome: J1HistoryOutcome
    reason_code: J1HistoryReason
    selected_evaluation_id: str | None = None
    source_anchor: EvidenceAnchor | None = None
    evidence_interval: tuple[J1EvidenceReference, ...] = ()
    interpreted_result: InterpretedChoice | None = None
    historically_applicable: bool = False
    reuse_eligible: bool = False
    satisfies_j2_prerequisite: bool = False

    def __post_init__(self) -> None:
        if type(self.target_anchor) is not EvidenceAnchor:
            raise TypeError("Target requires an EvidenceAnchor.")
        for value in (self.min_confidence, self.min_probability_margin):
            if type(value) is not Fraction:
                raise TypeError("Effective thresholds must be exact Fractions.")
            if not 0 <= value <= 1:
                raise ValueError("Effective thresholds must be within [0, 1].")
        if (
            type(self.outcome) is not J1HistoryOutcome
            or type(self.reason_code) is not J1HistoryReason
        ):
            raise TypeError("Outcome and reason require their controlled enums.")
        expected_outcome = (
            J1HistoryOutcome.UNSUPPORTED_EVIDENCE
            if self.reason_code in _UNSUPPORTED
            else J1HistoryOutcome.RESOLVED
            if self.reason_code in _RESOLVED
            else J1HistoryOutcome.NO_APPLICABLE_RESULT
        )
        if self.outcome is not expected_outcome:
            raise ValueError("Outcome and reason do not match.")
        for flag in (
            self.historically_applicable,
            self.reuse_eligible,
            self.satisfies_j2_prerequisite,
        ):
            if type(flag) is not bool:
                raise TypeError("Resolution flags must be built-in booleans.")
        selected = self.reason_code not in _UNSELECTED
        if selected != (self.selected_evaluation_id is not None) or selected != (
            self.source_anchor is not None
        ):
            raise ValueError(
                "Reason requires exact selected evaluation/source presence."
            )
        if type(self.evidence_interval) is not tuple or any(
            type(ref) is not J1EvidenceReference for ref in self.evidence_interval
        ):
            raise TypeError("Evidence interval must contain immutable references.")
        if selected:
            _validate_identifier(self.selected_evaluation_id)
            self._validate_interval()
        elif self.evidence_interval:
            raise ValueError("Unselected results cannot contain an evidence interval.")
        resolved = self.outcome is J1HistoryOutcome.RESOLVED
        if resolved != (self.interpreted_result is not None):
            raise ValueError("Only resolved outcomes contain an interpreted result.")
        expected_flags = (False, False, False)
        if resolved:
            result = self.interpreted_result
            if type(result) is not InterpretedChoice:
                raise TypeError("Resolved result requires an InterpretedChoice.")
            if (
                result.request.question_kind != "J1"
                or result.request.anchor != self.source_anchor
                or result.min_confidence != self.min_confidence
                or result.min_probability_margin != self.min_probability_margin
            ):
                raise ValueError(
                    "Interpretation must retain source anchor and effective thresholds."
                )
            if self.source_anchor.status not in (None, "NEED_INFO", "HUMAN_REVIEW"):
                raise ValueError(
                    "Terminal source roles cannot produce a resolved result."
                )
            expected_reason = (
                J1HistoryReason.UNRELIABLE
                if not result.reliability.reliable
                else J1HistoryReason.RELIABLE_NON_COVERED
                if result.covered_category is None
                else J1HistoryReason.RELIABLE_CATEGORY_MATCH
                if result.matches_selected_category
                else J1HistoryReason.RELIABLE_CATEGORY_MISMATCH
            )
            if self.reason_code is not expected_reason:
                raise ValueError("Reason contradicts interpreted reliability/category.")
            reusable = result.reliability.reliable
            expected_flags = (
                True,
                reusable,
                reusable
                and result.covered_category is not None
                and result.matches_selected_category,
            )
        if (
            self.historically_applicable,
            self.reuse_eligible,
            self.satisfies_j2_prerequisite,
        ) != expected_flags:
            raise ValueError("Flags contradict the F2 result matrix.")
        if (
            self.reason_code is J1HistoryReason.INELIGIBLE_SOURCE_STATE
            and self.source_anchor.status in (None, "NEED_INFO", "HUMAN_REVIEW")
        ):
            raise ValueError(
                "Ineligible-source reason requires a terminal source role."
            )

    def _validate_interval(self) -> None:
        source, target = self.source_anchor, self.target_anchor
        if type(source) is not EvidenceAnchor:
            raise TypeError("Source requires an EvidenceAnchor.")
        if (
            source.claim_id != target.claim_id
            or source.evidence_version > target.evidence_version
            or source.state_version > target.state_version
        ):
            raise ValueError("Source coordinates must be same-claim and non-later.")
        interval = self.evidence_interval
        if len(interval) != target.evidence_version - source.evidence_version + 1:
            raise ValueError("Selected result requires its complete evidence interval.")
        for offset, ref in enumerate(interval):
            if (
                ref.claim_id != target.claim_id
                or ref.evidence_version != source.evidence_version + offset
            ):
                raise ValueError(
                    "Evidence interval must be same-claim and consecutive."
                )
        if (
            interval[0].revision_id != source.revision_id
            or interval[-1].revision_id != target.revision_id
            or len({ref.revision_id for ref in interval}) != len(interval)
        ):
            raise ValueError("Evidence interval contradicts source/target references.")


def resolve_historical_j1(
    connection: sqlite3.Connection, *, target: EvidenceAnchor, settings: Settings
) -> J1HistoryResolution:
    """Resolve historical J1 applicability in the caller's consistent snapshot.

    Requires standard text decoding and an explicit caller-owned transaction;
    a deferred read transaction suffices. No writes, connection-setting changes,
    commits or rollbacks occur. Observations can include pending caller work and
    establish neither committed durability nor future freshness. Terminal targets
    remain descriptively assessable. Source lifecycle coordinates retain their
    trusted-persistence meaning; no admission, execution or application permission
    is established. Effective thresholds reassess reliability, not past settings.
    """
    # Private acquisition/selection modules depend on the contracts above.
    from expense_approval._historical_j1_resolver import _resolve_historical_j1

    return _resolve_historical_j1(connection, target=target, settings=settings)
