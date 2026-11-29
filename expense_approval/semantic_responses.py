"""Offline J1/J2 response interpretation; no execution or outcome authority."""

import json
import math
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Never, cast

from expense_approval.claim_input import ReimbursementCategory
from expense_approval.semantic_requests import ConstructedRequest
from expense_approval.settings import Settings

_FAILURE_REASONS = {
    "MISSING": frozenset({"MISSING_RESPONSE"}),
    "INVALID": frozenset(
        {
            "INVALID_JSON",
            "DUPLICATE_KEY",
            "INVALID_TEXT_ENCODING",
            "INVALID_STRUCTURE",
            "MISSING_FIELD",
            "INVALID_FIELD_TYPE",
            "ERROR_PAYLOAD",
            "INVALID_NUMBER",
            "INCOMPLETE_DISTRIBUTION",
            "INVALID_DISTRIBUTION_TOTAL",
            "SELECTED_LABEL_NOT_MAXIMUM",
        }
    ),
    "UNSUPPORTED": frozenset(
        {
            "QUESTION_SET_MISMATCH",
            "ANSWER_KIND_UNSUPPORTED",
            "LABEL_SET_UNSUPPORTED",
            "MODEL_MISMATCH",
            "NUMBER_REPRESENTATION_UNSUPPORTED",
        }
    ),
}


class ResponseInterpretationError(ValueError):
    """Unusable supplied material, described only by safe allowlisted codes."""

    def __init__(self, *, kind: str, reason: str) -> None:
        if type(kind) is not str or type(reason) is not str:
            raise TypeError("Failure kind and reason must be built-in strings.")
        if kind not in _FAILURE_REASONS or reason not in _FAILURE_REASONS[kind]:
            raise ValueError("Failure kind and reason must be an approved pair.")
        self._kind = kind
        self._reason = reason
        super().__init__(f"{kind}: {reason}")

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def reason(self) -> str:
        return self._reason


def _fail(kind: str, reason: str) -> Never:
    raise ResponseInterpretationError(kind=kind, reason=reason) from None


@dataclass(frozen=True, slots=True, repr=False)
class ReliabilityAssessment:
    """Independent numerical checks; no distribution, provenance or claim authority."""

    confidence: Fraction
    margin: Fraction
    min_confidence: Fraction
    min_probability_margin: Fraction

    def __post_init__(self) -> None:
        for name in (
            "confidence",
            "margin",
            "min_confidence",
            "min_probability_margin",
        ):
            value = getattr(self, name)
            if type(value) is not Fraction:
                raise TypeError(f"{name} must be an exact Fraction.")
            if not 0 <= value <= 1:
                raise ValueError(f"{name} must be within [0, 1].")

    @property
    def confidence_passes(self) -> bool:
        return self.confidence >= self.min_confidence

    @property
    def margin_passes(self) -> bool:
        return self.margin >= self.min_probability_margin

    @property
    def reliable(self) -> bool:
        return self.confidence_passes and self.margin_passes


@dataclass(frozen=True, slots=True, repr=False)
class _JSONNumber:
    """Exact parser-supplied numeric text, without numeric conversion."""

    text: str


class _DuplicateMember(ValueError):
    """Private parser signal that carries no supplied member name or value."""


class _NonstandardConstant(ValueError):
    """Private parser signal that carries no supplied constant text."""


def _unique_response_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise _DuplicateMember
        result[name] = value
    return result


def _reject_constant(value: str) -> Never:
    raise _NonstandardConstant


def _validate_decoded_text(value: object) -> None:
    # Iteration avoids adding a recursion limit after the JSON decoder succeeds.
    pending = [value]
    while pending:
        current = pending.pop()
        if type(current) is str:
            try:
                current.encode("utf-8")
            except UnicodeEncodeError:
                _fail("INVALID", "INVALID_TEXT_ENCODING")
        elif type(current) is dict:
            pending.extend(current.keys())
            pending.extend(current.values())
        elif type(current) is list:
            pending.extend(current)


def _parse_response_json(response_json: str | None) -> dict[str, object]:
    """Validate the parsing boundary, not Choice fields or request compatibility.

    Only None and built-in strings are supported. Numeric tokens are retained
    exactly, including extreme representations, without representation limits
    or conversion. Returned containers are private, detached parsing material.
    Expected parse failures have safe codes; unexpected/resource failures escape.
    This is not comprehensive resource-exhaustion protection.
    """
    if response_json is not None and type(response_json) is not str:
        raise TypeError("Response must be built-in string text or None.")
    if response_json is None or not response_json.strip(" \t\r\n"):
        _fail("MISSING", "MISSING_RESPONSE")
    try:
        response_json.encode("utf-8")
    except UnicodeEncodeError:
        _fail("INVALID", "INVALID_TEXT_ENCODING")

    try:
        parsed = json.loads(
            response_json,
            object_pairs_hook=_unique_response_object,
            parse_int=_JSONNumber,
            parse_float=_JSONNumber,
            parse_constant=_reject_constant,
        )
    except _DuplicateMember:
        _fail("INVALID", "DUPLICATE_KEY")
    except (json.JSONDecodeError, _NonstandardConstant, RecursionError):
        _fail("INVALID", "INVALID_JSON")

    _validate_decoded_text(parsed)
    if type(parsed) is not dict:
        _fail("INVALID", "INVALID_STRUCTURE")
    if parsed.get("error") is not None:
        _fail("INVALID", "ERROR_PAYLOAD")
    return parsed


@dataclass(frozen=True, slots=True, repr=False)
class _ResponseFields:
    """Compatible response fields; probability numeric validity is not established."""

    response_model: str
    chosen_label: str
    confidence: _JSONNumber
    probabilities: tuple[tuple[str, object], ...]


def _require_response_field[FieldValue](
    fields: dict[str, object],
    name: str,
    expected_type: type[FieldValue],
    *,
    type_reason: str = "INVALID_FIELD_TYPE",
) -> FieldValue:
    if name not in fields:
        _fail("INVALID", "MISSING_FIELD")
    value = fields[name]
    if type(value) is not expected_type:
        _fail("INVALID", type_reason)
    return cast(FieldValue, value)


def _validate_response_fields(
    *, request: ConstructedRequest, response_json: str | None
) -> _ResponseFields:
    """Check F3 steps 7-16 after parsing, without numeric or reliability checks.

    The request must be a normally initialized exact ConstructedRequest. Its
    public attributes supply all expected identities and labels. Unknown metadata
    is uninterpreted; global parsing checks still cover it. Returned probability
    values are detached private parsing material, not immutable semantic results.
    """
    if type(request) is not ConstructedRequest:
        raise TypeError("Request must be a ConstructedRequest.")
    root = _parse_response_json(response_json)
    response_model = _require_response_field(root, "model", str)
    answers = _require_response_field(root, "answers", dict)

    if any(name != request.question_name for name in answers):
        _fail("UNSUPPORTED", "QUESTION_SET_MISMATCH")
    answer = _require_response_field(answers, request.question_name, dict)
    answer_kind = _require_response_field(answer, "type", str)
    chosen_label = _require_response_field(answer, "choice", str)
    confidence = _require_response_field(
        answer, "confidence", _JSONNumber, type_reason="INVALID_NUMBER"
    )
    probabilities = _require_response_field(answer, "probabilities", dict)

    if response_model != request.model_version:
        _fail("UNSUPPORTED", "MODEL_MISMATCH")
    if answer_kind != "choice":
        _fail("UNSUPPORTED", "ANSWER_KIND_UNSUPPORTED")
    expected_labels = tuple(label for label, _ in request.criteria)
    if chosen_label not in expected_labels:
        _fail("UNSUPPORTED", "LABEL_SET_UNSUPPORTED")
    if any(label not in expected_labels for label in probabilities):
        _fail("UNSUPPORTED", "LABEL_SET_UNSUPPORTED")
    if any(label not in probabilities for label in expected_labels):
        _fail("INVALID", "INCOMPLETE_DISTRIBUTION")

    return _ResponseFields(
        response_model=response_model,
        chosen_label=chosen_label,
        confidence=confidence,
        probabilities=tuple((label, probabilities[label]) for label in expected_labels),
    )


@dataclass(frozen=True, slots=True, repr=False)
class _ValidatedResponse:
    """Private compatible, mathematically consistent values; no execution authority."""

    response_model: str
    chosen_label: str
    confidence: Fraction
    probabilities: tuple[tuple[str, Fraction], ...]


def _convert_unit_number(value: object) -> Fraction:
    """Convert a parser token exactly after F1 representation and range checks."""
    if type(value) is not _JSONNumber:
        _fail("INVALID", "INVALID_NUMBER")
    token = value.text
    if len(token) > 128:
        _fail("UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED")
    mantissa, exponent_marker, exponent_text = token.lower().partition("e")
    if len(mantissa.lstrip("-").replace(".", "")) > 64:
        _fail("UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED")
    exponent = int(exponent_text) if exponent_marker else 0
    if not -64 <= exponent <= 64:
        _fail("UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED")

    # The private parser already established JSON numeric syntax. With these
    # bounds, construction is exact and cannot expand an enormous exponent.
    # Decimal construction/comparison and Fraction conversion do not use rounded
    # Decimal arithmetic. Unexpected conversion failures deliberately propagate.
    decimal_value = Decimal(token)
    if not 0 <= decimal_value <= 1:
        _fail("INVALID", "INVALID_NUMBER")
    return Fraction(decimal_value)


def _validate_response(
    *, request: ConstructedRequest, response_json: str | None
) -> _ValidatedResponse:
    """Complete F3 validity through step 19; no margin or reliability assessment.

    Numeric validation follows request-criteria order, not response member order.
    Returned values retain no mutable parsing containers. Compatibility and exact
    mathematical consistency establish no provider provenance, claim freshness,
    committed durability, inference eligibility or outcome authority.
    """
    fields = _validate_response_fields(request=request, response_json=response_json)
    confidence = _convert_unit_number(fields.confidence)
    probabilities = tuple(
        (label, _convert_unit_number(value)) for label, value in fields.probabilities
    )
    total = sum((value for _, value in probabilities), Fraction(0))
    if not Fraction(99, 100) <= total <= Fraction(101, 100):
        _fail("INVALID", "INVALID_DISTRIBUTION_TOTAL")
    if dict(probabilities)[fields.chosen_label] != max(
        value for _, value in probabilities
    ):
        _fail("INVALID", "SELECTED_LABEL_NOT_MAXIMUM")
    return _ValidatedResponse(
        response_model=fields.response_model,
        chosen_label=fields.chosen_label,
        confidence=confidence,
        probabilities=probabilities,
    )


@dataclass(frozen=True, slots=True, repr=False)
class InterpretedChoice:
    """Consistent supplied material, without provenance, freshness or routing authority."""

    request: ConstructedRequest
    response_json: str
    min_confidence: Fraction
    min_probability_margin: Fraction

    response_model: str = field(init=False)
    chosen_label: str = field(init=False)
    probabilities: tuple[tuple[str, Fraction], ...] = field(init=False)
    reliability: ReliabilityAssessment = field(init=False)
    interpretation_revision: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.request) is not ConstructedRequest:
            raise TypeError("Request must be a ConstructedRequest.")
        for name in ("min_confidence", "min_probability_margin"):
            threshold = getattr(self, name)
            if type(threshold) is not Fraction:
                raise TypeError(f"{name} must be an exact Fraction.")
            if not 0 <= threshold <= 1:
                raise ValueError(f"{name} must be within [0, 1].")

        validated = _validate_response(
            request=self.request, response_json=self.response_json
        )
        ranked_probabilities = sorted(
            (probability for _, probability in validated.probabilities), reverse=True
        )
        margin = ranked_probabilities[0] - ranked_probabilities[1]
        reliability = ReliabilityAssessment(
            confidence=validated.confidence,
            margin=margin,
            min_confidence=self.min_confidence,
            min_probability_margin=self.min_probability_margin,
        )

        object.__setattr__(self, "response_model", validated.response_model)
        object.__setattr__(self, "chosen_label", validated.chosen_label)
        object.__setattr__(self, "probabilities", validated.probabilities)
        object.__setattr__(self, "reliability", reliability)
        object.__setattr__(self, "interpretation_revision", "j1-j2-choice-v1")

    @property
    def probability_total(self) -> Fraction:
        return sum((probability for _, probability in self.probabilities), Fraction(0))

    @property
    def winning_probability(self) -> Fraction:
        return next(
            probability
            for label, probability in self.probabilities
            if label == self.chosen_label
        )

    @property
    def covered_category(self) -> ReimbursementCategory | None:
        if self.request.question_kind != "J1":
            return None
        try:
            return ReimbursementCategory(self.chosen_label)
        except ValueError:
            return None

    @property
    def matches_selected_category(self) -> bool | None:
        category = self.covered_category
        return None if category is None else category == self.request.selected_category


def _settings_threshold(value: float, name: str) -> Fraction:
    """Validate one threshold before exact decimal-string conversion."""
    if type(value) is not float:
        raise TypeError(f"{name} must be a built-in float.")
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be finite and within [0, 1].")
    return Fraction(str(value))


def interpret_semantic_response(
    *,
    request: ConstructedRequest,
    response_json: str | None,
    settings: Settings,
) -> InterpretedChoice:
    """Interpret supplied text offline using only the two Settings thresholds.

    Request and Settings must be normally initialized exact public values.
    No credentials or configuration sources are accessed or retained. Successful
    interpretation does not establish execution, prior J1 success or reimbursement
    eligibility. Valid but unreliable semantic choices return normally.
    """
    if type(request) is not ConstructedRequest:
        raise TypeError("Request must be a ConstructedRequest.")
    if type(settings) is not Settings:
        raise TypeError("Settings must be a Settings instance.")
    min_confidence = _settings_threshold(
        settings.jev_min_confidence, "jev_min_confidence"
    )
    min_probability_margin = _settings_threshold(
        settings.jev_min_probability_margin, "jev_min_probability_margin"
    )
    return InterpretedChoice(
        request=request,
        response_json=response_json,
        min_confidence=min_confidence,
        min_probability_margin=min_probability_margin,
    )
