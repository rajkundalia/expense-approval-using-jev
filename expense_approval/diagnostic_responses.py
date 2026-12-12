"""Offline Noul/Score findings; no claim routing or execution authority."""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from expense_approval.diagnostic_requests import DiagnosticRequest
from expense_approval.semantic_responses import (
    ResponseInterpretationError,
    _convert_unit_number,
    _fail,
    _JSONNumber,
    _parse_response_json,
    _require_response_field,
)


@dataclass(frozen=True, slots=True)
class DiagnosticFailure:
    """Controlled interpretation failure, excluding supplied text and secrets."""

    kind: str
    reason: str

    def __post_init__(self):
        ResponseInterpretationError(kind=self.kind, reason=self.reason)


def _number(value, maximum=1):
    if maximum == 1:
        return _convert_unit_number(value)
    # Score shares the parser's exact token and representation bounds, with
    # its own [0,2] range. Decimal/Fraction construction does not round.
    if type(value) is not _JSONNumber:
        _fail("INVALID", "INVALID_NUMBER")
    token = value.text
    mantissa, _, exponent = token.lower().partition("e")
    if (
        len(token) > 128
        or len(mantissa.lstrip("-").replace(".", "")) > 64
        or not -64 <= int(exponent or "0") <= 64
    ):
        _fail("UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED")
    number = Fraction(Decimal(token))
    if not 0 <= number <= maximum:
        _fail("INVALID", "INVALID_NUMBER")
    return number


def _interpret(request, response_json):
    root = _parse_response_json(response_json)
    model = _require_response_field(root, "model", str)
    answers = _require_response_field(root, "answers", dict)
    if model != request.model_version:
        _fail("UNSUPPORTED", "MODEL_MISMATCH")
    if any(name != request.question_name for name in answers):
        _fail("UNSUPPORTED", "QUESTION_SET_MISMATCH")
    answer = _require_response_field(answers, request.question_name, dict)
    kind = _require_response_field(answer, "type", str)
    if kind != ("noul" if request.question_kind == "J3" else "score"):
        _fail("UNSUPPORTED", "ANSWER_KIND_UNSUPPORTED")
    if request.question_kind == "J3":
        return (
            model,
            _number(_require_response_field(answer, "noul", _JSONNumber)),
            None,
            (),
            None,
        )
    score = _number(_require_response_field(answer, "score", _JSONNumber), 2)
    confidence = _number(_require_response_field(answer, "confidence", _JSONNumber))
    legend = _require_response_field(answer, "legend", dict)
    probabilities = _require_response_field(answer, "probabilities", dict)
    levels = ("0", "1", "2")
    if any(key not in levels for key in legend.keys() | probabilities.keys()):
        _fail("UNSUPPORTED", "LABEL_SET_UNSUPPORTED")
    if set(legend) != set(levels) or set(probabilities) != set(levels):
        _fail("INVALID", "INCOMPLETE_DISTRIBUTION")
    if any(type(value) not in (str, dict, list) for value in legend.values()):
        _fail("INVALID", "INVALID_FIELD_TYPE")
    distribution = tuple(
        (int(level), _number(probabilities[level])) for level in levels
    )
    if (
        not Fraction(99, 100)
        <= sum((p for _, p in distribution), Fraction())
        <= Fraction(101, 100)
    ):
        _fail("INVALID", "INVALID_DISTRIBUTION_TOTAL")
    # Keep supported nested legend content immutable as JSON text. It need not
    # echo the request wording. Optional metadata stays in original response_json.
    legend_json = _plain_json(legend)
    return model, score, confidence, distribution, legend_json


def _plain_json(value):
    """Serialize parser tokens without altering numeric metadata or nested legend."""
    if type(value) is _JSONNumber:
        return value.text
    if type(value) is dict:
        return (
            "{"
            + ",".join(
                json.dumps(key) + ":" + _plain_json(item) for key, item in value.items()
            )
            + "}"
        )
    if type(value) is list:
        return "[" + ",".join(_plain_json(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=True, allow_nan=False)


@dataclass(frozen=True, slots=True, repr=False)
class DiagnosticFinding:
    """Validated supplied material, with neither provenance nor freshness authority.

    Original JSON retains optional usage/id/provider metadata. No confidence or
    distribution is invented for Noul. J4 score is not a routing threshold.
    """

    request: DiagnosticRequest
    response_json: str
    response_model: str = field(init=False)
    value: Fraction = field(init=False)
    confidence: Fraction | None = field(init=False)
    probabilities: tuple[tuple[int, Fraction], ...] = field(init=False)
    legend_json: str | None = field(init=False)

    def __post_init__(self):
        if type(self.request) is not DiagnosticRequest:
            raise TypeError("Request must be a DiagnosticRequest.")
        values = _interpret(self.request, self.response_json)
        for name, value in zip(
            ("response_model", "value", "confidence", "probabilities", "legend_json"),
            values,
            strict=True,
        ):
            object.__setattr__(self, name, value)

    @property
    def interpretation_revision(self):
        return self.request.interpretation_revision


def interpret_diagnostic_response(*, request, response_json):
    """Return an immutable finding or controlled failure; programmer errors escape."""
    try:
        return DiagnosticFinding(request, response_json)
    except ResponseInterpretationError as error:
        return DiagnosticFailure(error.kind, error.reason)
