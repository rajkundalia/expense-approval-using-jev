"""F2 value matrix: historical findings never grant execution authority."""

from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from itertools import product

import pytest
from test_decision_policy import make_result

from expense_approval import historical_j1 as history
from expense_approval.historical_j1 import (
    J1EvidenceReference,
    J1HistoryResolution,
)
from expense_approval.historical_j1 import (
    J1HistoryOutcome as Outcome,
)
from expense_approval.historical_j1 import (
    J1HistoryReason as Reason,
)
from expense_approval.semantic_responses import _FAILURE_REASONS

SOURCE = make_result().request.anchor
TARGET = replace(
    SOURCE,
    revision_id="target-revision",
    evidence_version=3,
    state_version=5,
    status="CANCELLED",
)
INTERVAL = tuple(
    J1EvidenceReference(SOURCE.claim_id, revision, version)
    for version, revision in enumerate(
        (SOURCE.revision_id, "middle-revision", TARGET.revision_id), 1
    )
)


def resolution(reason=Reason.SELECTED_PENDING, **changes):
    unsupported = {
        Reason.TARGET_EVIDENCE_UNSUPPORTED,
        Reason.REQUEST_SNAPSHOT_UNSUPPORTED,
        Reason.CONTINUITY_UNPROVABLE,
        *(Reason(name) for name in _FAILURE_REASONS["UNSUPPORTED"]),
    }
    values = dict(
        target_anchor=TARGET,
        min_confidence=Fraction(7, 10),
        min_probability_margin=Fraction(3, 10),
        outcome=Outcome.UNSUPPORTED_EVIDENCE
        if reason in unsupported
        else Outcome.NO_APPLICABLE_RESULT,
        reason_code=reason,
        selected_evaluation_id="evaluation",
        source_anchor=SOURCE,
        evidence_interval=INTERVAL,
    )
    if reason in (
        Reason.NO_CANDIDATE,
        Reason.NO_CONTINUOUS_CANDIDATE,
        Reason.TARGET_EVIDENCE_UNSUPPORTED,
    ):
        values.update(
            selected_evaluation_id=None, source_anchor=None, evidence_interval=()
        )
    if reason is Reason.INELIGIBLE_SOURCE_STATE:
        values["source_anchor"] = replace(SOURCE, status="PROCESSABLE")
    values.update(changes)
    return J1HistoryResolution(**values)


@pytest.mark.parametrize(
    "reason",
    [
        reason
        for reason in Reason
        if reason
        not in {
            Reason.UNRELIABLE,
            Reason.RELIABLE_CATEGORY_MATCH,
            Reason.RELIABLE_CATEGORY_MISMATCH,
            Reason.RELIABLE_NON_COVERED,
        }
    ],
)
def test_every_nonresolved_reason_has_exact_absence_and_flag_contract(reason):
    value = resolution(reason)
    assert value.interpreted_result is None
    assert (
        not value.historically_applicable
        and not value.reuse_eligible
        and not value.satisfies_j2_prerequisite
    )
    assert value.target_anchor is TARGET
    for field in (
        "historically_applicable",
        "reuse_eligible",
        "satisfies_j2_prerequisite",
    ):
        with pytest.raises(ValueError):
            replace(value, **{field: True})
    with pytest.raises(ValueError):
        replace(value, interpreted_result=make_result())
    for outcome in Outcome:
        if outcome is not value.outcome:
            with pytest.raises(ValueError):
                replace(value, outcome=outcome)
    if value.source_anchor is None:
        with pytest.raises(ValueError):
            replace(value, selected_evaluation_id="evaluation")
        with pytest.raises(ValueError):
            replace(value, source_anchor=SOURCE)
        with pytest.raises(ValueError):
            replace(value, evidence_interval=INTERVAL)
    else:
        with pytest.raises(ValueError):
            replace(value, source_anchor=None)
        with pytest.raises(ValueError):
            replace(value, selected_evaluation_id=None)
        with pytest.raises(ValueError):
            replace(value, evidence_interval=())


@pytest.mark.parametrize(
    "label,reliable,reason,flags",
    [
        ("WELLNESS", True, Reason.RELIABLE_CATEGORY_MATCH, (True, True, True)),
        ("SMARTPHONE", True, Reason.RELIABLE_CATEGORY_MISMATCH, (True, True, False)),
        ("OTHER", True, Reason.RELIABLE_NON_COVERED, (True, True, False)),
        (
            "INSUFFICIENT_INFORMATION",
            True,
            Reason.RELIABLE_NON_COVERED,
            (True, True, False),
        ),
        ("MIXED_ITEMS", True, Reason.RELIABLE_NON_COVERED, (True, True, False)),
        ("WELLNESS", False, Reason.UNRELIABLE, (True, False, False)),
        ("OTHER", False, Reason.UNRELIABLE, (True, False, False)),
    ],
)
def test_resolved_flags_come_from_effective_interpretation_and_original_source(
    label, reliable, reason, flags
):
    interpreted = make_result(label, confidence=0.70 if reliable else 0.69)
    value = resolution(
        reason,
        outcome=Outcome.RESOLVED,
        interpreted_result=interpreted,
        historically_applicable=flags[0],
        reuse_eligible=flags[1],
        satisfies_j2_prerequisite=flags[2],
    )
    assert value.interpreted_result is interpreted
    assert value.interpreted_result.request.anchor == SOURCE
    assert value.target_anchor.status == "CANCELLED"
    for attempted in product((False, True), repeat=3):
        if attempted != flags:
            with pytest.raises(ValueError):
                replace(
                    value,
                    historically_applicable=attempted[0],
                    reuse_eligible=attempted[1],
                    satisfies_j2_prerequisite=attempted[2],
                )
    with pytest.raises(ValueError):
        replace(value, min_confidence=Fraction(71, 100))
    with pytest.raises(ValueError):
        replace(value, min_probability_margin=Fraction(31, 100))
    with pytest.raises(ValueError):
        replace(value, source_anchor=TARGET, evidence_interval=(INTERVAL[-1],))
    with pytest.raises(ValueError):
        replace(value, interpreted_result=make_result(kind="J2"))
    with pytest.raises(ValueError):
        replace(
            value,
            reason_code=Reason.UNRELIABLE if reliable else Reason.RELIABLE_NON_COVERED,
        )


@pytest.mark.parametrize("kind", list(_FAILURE_REASONS))
def test_response_error_reasons_preserve_existing_allowlists(kind):
    for code in _FAILURE_REASONS[kind]:
        value = resolution(Reason(code))
        assert value.reason_code.value == code
        assert value.outcome is (
            Outcome.UNSUPPORTED_EVIDENCE
            if kind == "UNSUPPORTED"
            else Outcome.NO_APPLICABLE_RESULT
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("min_confidence", 0.7),
        ("min_probability_margin", True),
        ("outcome", "NO_APPLICABLE_RESULT"),
        ("reason_code", "SELECTED_PENDING"),
        ("historically_applicable", 0),
        ("reuse_eligible", 1),
        ("satisfies_j2_prerequisite", None),
        ("target_anchor", None),
        ("source_anchor", "source"),
        ("evidence_interval", list(INTERVAL)),
        ("selected_evaluation_id", 1),
    ],
)
def test_contracts_reject_wrong_internal_types(field, value):
    with pytest.raises(TypeError):
        resolution(**{field: value})


@pytest.mark.parametrize(
    "changes",
    [
        {"min_confidence": Fraction(-1)},
        {"min_probability_margin": Fraction(101, 100)},
        {"selected_evaluation_id": " "},
        {"source_anchor": replace(SOURCE, claim_id="another-claim")},
        {"source_anchor": replace(SOURCE, state_version=6)},
        {"source_anchor": replace(SOURCE, evidence_version=4)},
        {"evidence_interval": (INTERVAL[0], INTERVAL[-1])},
        {"evidence_interval": tuple(reversed(INTERVAL))},
        {
            "evidence_interval": (
                INTERVAL[0],
                replace(INTERVAL[1], revision_id=SOURCE.revision_id),
                INTERVAL[-1],
            )
        },
        {
            "evidence_interval": (
                INTERVAL[0],
                replace(INTERVAL[1], claim_id="another-claim"),
                INTERVAL[-1],
            )
        },
    ],
)
def test_contracts_reject_contradictory_intervals_and_values(changes):
    with pytest.raises(ValueError):
        resolution(**changes)


def test_same_evidence_reference_with_later_state_and_no_public_incomplete_resolver():
    target = replace(SOURCE, status="PROCESSABLE", state_version=5)
    value = resolution(target_anchor=target, evidence_interval=(INTERVAL[0],))
    assert value.source_anchor.status is None
    assert value.target_anchor.status == "PROCESSABLE"
    for obj, attr in ((value, "reuse_eligible"), (INTERVAL[0], "revision_id")):
        with pytest.raises(FrozenInstanceError):
            setattr(obj, attr, None)
        assert not hasattr(obj, "__dict__")
    assert not hasattr(history, "resolve_historical_j1")
    assert "claim-sensitive" not in repr(value)


@pytest.mark.parametrize("version", [True, 0, -1, "1"])
def test_evidence_reference_versions(version):
    with pytest.raises((TypeError, ValueError)):
        J1EvidenceReference("claim", "revision", version)
