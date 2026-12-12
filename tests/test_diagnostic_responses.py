"""Offline diagnostic numerical and compatibility boundaries, without routing."""

import json
from dataclasses import FrozenInstanceError
from fractions import Fraction

import pytest

from expense_approval.diagnostic_requests import (
    DiagnosticRequest,
    J3Provenance,
    J4Provenance,
    SemanticEvidence,
)
from expense_approval.diagnostic_responses import (
    DiagnosticFailure,
    DiagnosticFinding,
    interpret_diagnostic_response,
)
from expense_approval.semantic_requests import EvidenceAnchor


@pytest.fixture
def requests():
    earlier = EvidenceAnchor("claim", "earlier", 1, "NEED_INFO", 2)
    accepted = EvidenceAnchor("claim", "response", 2, "NEED_INFO", 3)
    evidence = SemanticEvidence("Running shoes", "WELLNESS", "For daily running")
    return {
        "J3": DiagnosticRequest(
            J3Provenance("J2_APPLICATION", "outcome", accepted, "outcome", "j2", "j1"),
            evidence,
        ),
        "J4": DiagnosticRequest(
            J4Provenance(
                "admission",
                accepted,
                "context",
                "obligation",
                earlier,
                earlier,
                "question",
                "question-v1",
                "Why?",
            ),
            evidence,
            SemanticEvidence("Running shoes", "WELLNESS", "Personal use"),
        ),
    }


def body(request):
    answer = (
        dict(type="noul", noul=0.73)
        if request.question_kind == "J3"
        else dict(
            type="score",
            score=1.7,
            confidence=0.8,
            legend={"0": "None", "1": {"text": "Partial"}, "2": ["Complete"]},
            probabilities={"0": 0.1, "1": 0.1, "2": 0.8},
        )
    )
    return dict(model=request.model_version, answers={request.question_name: answer})


def interpret(request, data):
    return interpret_diagnostic_response(
        request=request, response_json=json.dumps(data)
    )


def test_noul_needs_no_confidence_and_retains_optional_metadata(requests):
    request = requests["J3"]
    data = body(request) | {"usage": {}, "id": "provider-id", "provider": "TypeSafe"}
    result = interpret(request, data)
    assert isinstance(result, DiagnosticFinding)
    assert result.value == Fraction(73, 100)
    assert (
        result.confidence is None
        and result.probabilities == ()
        and result.legend_json is None
    )
    assert json.loads(result.response_json) == data
    assert result.interpretation_revision == "j3-noul-v1"
    with pytest.raises(FrozenInstanceError):
        result.value = Fraction(1)


@pytest.mark.parametrize("total", [0.99, 1.01])
def test_fractional_score_accepts_rounding_without_weighted_equality(requests, total):
    request = requests["J4"]
    data = body(request)
    answer = data["answers"][request.question_name]
    answer["score"] = 0.4  # Deliberately differs from the distribution's mean.
    answer["probabilities"] = {"0": 0.2, "1": 0.3, "2": total - 0.5}
    result = interpret(request, data)
    assert isinstance(result, DiagnosticFinding)
    assert result.value == Fraction(2, 5) and result.confidence == Fraction(4, 5)
    assert tuple(level for level, _ in result.probabilities) == (0, 1, 2)
    assert json.loads(result.legend_json) == answer["legend"]
    assert result.interpretation_revision == "j4-score-v1"


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("score", 2.1, "INVALID_NUMBER"),
        ("confidence", -0.1, "INVALID_NUMBER"),
        ("probabilities", {"0": -0.1, "1": 0.5, "2": 0.6}, "INVALID_NUMBER"),
        ("probabilities", {"0": 1.1, "1": 0, "2": 0}, "INVALID_NUMBER"),
        ("probabilities", {"0": 0.1, "1": 0.9}, "INCOMPLETE_DISTRIBUTION"),
        ("probabilities", {"0": 0.2, "1": 0.3, "2": 0.6}, "INVALID_DISTRIBUTION_TOTAL"),
        (
            "legend",
            {"0": "None", "1": "Partial", "3": "Other"},
            "LABEL_SET_UNSUPPORTED",
        ),
        ("score", True, "INVALID_FIELD_TYPE"),
        ("probabilities", {"0": 0.1, "1": float("inf"), "2": 0.9}, "INVALID_JSON"),
        (
            "probabilities",
            {"0": 0.2, "1": 0.3, "2": 0.48},
            "INVALID_DISTRIBUTION_TOTAL",
        ),
    ],
)
def test_score_rejects_distinct_invalid_fields(requests, field, value, reason):
    request = requests["J4"]
    data = body(request)
    data["answers"][request.question_name][field] = value
    result = interpret(request, data)
    assert isinstance(result, DiagnosticFailure) and result.reason == reason


@pytest.mark.parametrize(
    "case,reason",
    [
        ("missing", "MISSING_RESPONSE"),
        ("malformed", "INVALID_JSON"),
        ("model", "MODEL_MISMATCH"),
        ("kind", "ANSWER_KIND_UNSUPPORTED"),
        ("missing-value", "MISSING_FIELD"),
        ("range", "INVALID_NUMBER"),
        ("nonfinite", "INVALID_JSON"),
        ("numeric-string", "INVALID_FIELD_TYPE"),
    ],
)
def test_noul_controlled_failures(requests, case, reason):
    request = requests["J3"]
    data = body(request)
    answer = data["answers"][request.question_name]
    if case == "model":
        data["model"] = "other"
    elif case == "kind":
        answer["type"] = "choice"
    elif case == "missing-value":
        del answer["noul"]
    elif case == "range":
        answer["noul"] = 1.1
    elif case == "numeric-string":
        answer["noul"] = "0.7"
    text = {
        "missing": None,
        "malformed": "{",
        "nonfinite": '{"model":"x","noul":NaN}',
    }.get(case, json.dumps(data))
    result = interpret_diagnostic_response(request=request, response_json=text)
    assert isinstance(result, DiagnosticFailure) and result.reason == reason
