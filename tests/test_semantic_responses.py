"""Focused contracts for the private strict-response parsing boundary."""

import json
from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timezone
from decimal import ROUND_UP, Decimal, InvalidOperation, localcontext
from fractions import Fraction

import pytest

from expense_approval import semantic_responses as responses
from expense_approval.claim_input import ReimbursementCategory
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.semantic_requests import (
    ConstructedRequest,
    build_semantic_request,
)
from expense_approval.settings import Settings


def assert_failure(text, kind, reason):
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._parse_response_json(text)
    error = caught.value
    assert error.kind == kind
    assert error.reason == reason
    assert error.args == (f"{kind}: {reason}",)
    assert error.__suppress_context__
    assert error.__cause__ is None
    return error


@pytest.mark.parametrize(
    "kind,reasons",
    [
        ("MISSING", ["MISSING_RESPONSE"]),
        (
            "INVALID",
            [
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
            ],
        ),
        (
            "UNSUPPORTED",
            [
                "QUESTION_SET_MISMATCH",
                "ANSWER_KIND_UNSUPPORTED",
                "LABEL_SET_UNSUPPORTED",
                "MODEL_MISMATCH",
                "NUMBER_REPRESENTATION_UNSUPPORTED",
            ],
        ),
    ],
)
def test_finalized_error_codes(kind, reasons):
    for reason in reasons:
        error = responses.ResponseInterpretationError(kind=kind, reason=reason)
        assert isinstance(error, ValueError)
        assert (error.kind, error.reason) == (kind, reason)
        assert str(error) == f"{kind}: {reason}"


@pytest.mark.parametrize(
    "kind,reason,exception",
    [
        (None, "INVALID_JSON", TypeError),
        ("INVALID", 1, TypeError),
        ("secret-kind", "INVALID_JSON", ValueError),
        ("INVALID", "secret-reason", ValueError),
        ("MISSING", "INVALID_JSON", ValueError),
        ("UNSUPPORTED", "QUESTION_REVISION_MISMATCH", ValueError),
    ],
)
def test_error_constructor_rejects_unapproved_pairs_safely(kind, reason, exception):
    with pytest.raises(exception) as caught:
        responses.ResponseInterpretationError(kind=kind, reason=reason)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("text", [None, "", " ", "\t\r\n "])
def test_missing_material(text):
    assert_failure(text, "MISSING", "MISSING_RESPONSE")


class StringSubclass(str):
    pass


@pytest.mark.parametrize("value", [{}, b"{}", 1, True, StringSubclass("")])
def test_programmer_response_type_precedes_missing_detection(value):
    with pytest.raises(TypeError):
        responses._parse_response_json(value)


@pytest.mark.parametrize(
    "text", ["null", "[]", '["text"]', "true", '"text"', "0", "1e999999999"]
)
def test_nonobject_roots_are_invalid_not_missing(text):
    assert_failure(text, "INVALID", "INVALID_STRUCTURE")


@pytest.mark.parametrize(
    "text",
    ["{", '{"x":1,}', "{} trailing", "{}\x00", "\ufeff{}", "\u00a0"],
)
def test_malformed_json(text):
    assert_failure(text, "INVALID", "INVALID_JSON")


@pytest.mark.parametrize(
    "text",
    [
        '{"x":1,"x":2}',
        '{"outer":{"x":1,"x":2}}',
        '{"outer":[{"x":1,"x":2}]}',
        r'{"x":1,"\u0078":2}',
    ],
)
def test_duplicate_decoded_members_everywhere(text):
    assert_failure(text, "INVALID", "DUPLICATE_KEY")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nonstandard_constants_in_metadata_are_invalid(constant):
    assert_failure('{"metadata":' + constant + "}", "INVALID", "INVALID_JSON")


def test_numeric_tokens_are_exact_and_never_converted():
    tokens = [
        "0",
        "-0",
        "1.2300",
        "1E+0003",
        "1e1000000000",
        "1e-1000000000",
        "0e-1000000000",
        "9" * 5000,
    ]
    text = '{"numbers":[' + ",".join(tokens) + '],"string":"1.2300"}'
    parsed = responses._parse_response_json(text)
    assert [number.text for number in parsed["numbers"]] == tokens
    assert all(type(number) is responses._JSONNumber for number in parsed["numbers"])
    assert parsed["string"] == "1.2300"
    assert type(parsed["string"]) is str
    assert parsed["numbers"][2] != parsed["string"]
    assert tokens[-1] not in repr(parsed["numbers"][-1])


@pytest.mark.parametrize("text", ['{"x":"\ud800"}', '{"\udfff":1}'])
def test_invalid_source_encoding(text):
    assert_failure(text, "INVALID", "INVALID_TEXT_ENCODING")


@pytest.mark.parametrize(
    "text", [r'{"x":"\ud800"}', r'{"\udfff":1}', r'{"x":["\ud800"]}']
)
def test_invalid_decoded_text_and_keys(text):
    assert_failure(text, "INVALID", "INVALID_TEXT_ENCODING")


def test_valid_text_and_detached_private_containers():
    text = ' \n{"x":" हिन्दी 😀 ","nested":[{"x":"same name allowed"}]}\t'
    first = responses._parse_response_json(text)
    assert first["x"] == " हिन्दी 😀 "
    assert responses._parse_response_json(r'{"x":"\ud83d\ude00"}')["x"] == "😀"
    first["nested"][0]["x"] = "changed"
    assert responses._parse_response_json(text)["nested"][0]["x"] == "same name allowed"


@pytest.mark.parametrize("payload", ["false", "0", '""', "[]", "{}"])
def test_every_nonnull_error_payload_is_rejected(payload):
    assert_failure('{"error":' + payload + "}", "INVALID", "ERROR_PAYLOAD")


def test_null_error_and_empty_object_are_accepted_only_at_parsing_boundary():
    assert responses._parse_response_json("{}") == {}
    assert responses._parse_response_json('{"error":null}') == {"error": None}


@pytest.mark.parametrize(
    "text,reason",
    [
        ("{invalid\ud800", "INVALID_TEXT_ENCODING"),
        (r'{"x":"\ud800","x":2}', "DUPLICATE_KEY"),
        (r'"\ud800"', "INVALID_TEXT_ENCODING"),
        (r'{"error":true,"metadata":"\ud800"}', "INVALID_TEXT_ENCODING"),
        ('{"error":true,"x":1,"x":2}', "DUPLICATE_KEY"),
        ('{"x":1,"x":2} trailing', "DUPLICATE_KEY"),
        ('{"x":1,"x":2,"later":NaN}', "INVALID_JSON"),
    ],
)
def test_representative_failure_precedence(text, reason):
    assert_failure(text, "INVALID", reason)


def test_single_parse_and_safe_parser_diagnostics(monkeypatch):
    original_loads = responses.json.loads
    calls = []

    def tracked_loads(text, **kwargs):
        calls.append(text)
        return original_loads(text, **kwargs)

    monkeypatch.setattr(responses.json, "loads", tracked_loads)
    text = '{"private-employee-text":}'
    error = assert_failure(text, "INVALID", "INVALID_JSON")
    assert calls == [text]
    assert "private-employee-text" not in str(error)
    assert "private-employee-text" not in repr(error)
    assert not hasattr(error, "doc")


def test_parser_recursion_failure_is_controlled(monkeypatch):
    def fail(*args, **kwargs):
        raise RecursionError("private parser details")

    monkeypatch.setattr(responses.json, "loads", fail)
    assert_failure("{}", "INVALID", "INVALID_JSON")


def test_decoded_text_walk_does_not_add_recursion_failure(monkeypatch):
    nested = "valid text"
    for _ in range(3000):
        nested = [nested]
    parsed = {"metadata": nested}
    monkeypatch.setattr(responses.json, "loads", lambda *args, **kwargs: parsed)
    assert responses._parse_response_json("{}") is parsed


@pytest.mark.parametrize(
    "failure",
    [
        MemoryError(),
        RuntimeError("unexpected"),
        ValueError("unexpected"),
        TypeError("unexpected"),
        KeyboardInterrupt(),
        SystemExit(),
    ],
)
def test_unexpected_and_resource_failures_propagate(monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(responses.json, "loads", fail)
    with pytest.raises(type(failure)) as caught:
        responses._parse_response_json("{}")
    assert caught.value is failure


@pytest.fixture(scope="module")
def request_contexts(tmp_path_factory):
    path = tmp_path_factory.mktemp("response-contexts") / "claims.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection:
        with write_transaction(connection):
            claim_id = insert_initial_claim(
                connection,
                raw_input={
                    "employee_id": "emp",
                    "merchant_name": "shop",
                    "invoice_number": "invoice",
                    "invoice_date": "2026-10-01",
                    "invoice_item_name": "Running shoes",
                    "invoice_item_amount": "100",
                    "reimbursement_category": "WELLNESS",
                    "requested_reimbursement": "100",
                    "employee_justification": "For running",
                },
                submitted_at=datetime(2026, 10, 31, tzinfo=timezone.utc),
            )
        return {
            kind: build_semantic_request(
                connection, claim_id=claim_id, question_kind=kind
            )
            for kind in ("J1", "J2")
        }


@pytest.fixture
def request_context(request_contexts):
    return request_contexts["J1"]


def response_body(request):
    labels = [label for label, _ in request.criteria]
    return {
        "model": request.model_version,
        "answers": {
            request.question_name: {
                "type": "choice",
                "choice": labels[0],
                "confidence": 0.9,
                "probabilities": {
                    label: 1 if index == 0 else 0 for index, label in enumerate(labels)
                },
            }
        },
    }


@pytest.fixture
def body(request_context):
    return response_body(request_context)


def assert_fields_failure(request, body, kind, reason):
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._validate_response_fields(
            request=request, response_json=json.dumps(body)
        )
    assert (caught.value.kind, caught.value.reason) == (kind, reason)


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_compatible_request_context_and_probability_order(request_contexts, kind):
    request = request_contexts[kind]
    snapshot = request.input_snapshot_json
    body = response_body(request)
    answer = body["answers"][request.question_name]
    answer["probabilities"] = dict(reversed(list(answer["probabilities"].items())))
    text = json.dumps(body)
    result = responses._validate_response_fields(request=request, response_json=text)
    assert result.response_model == request.model_version
    assert result.chosen_label == request.criteria[0][0]
    assert result.confidence.text == "0.9"
    assert tuple(label for label, _ in result.probabilities) == tuple(
        label for label, _ in request.criteria
    )
    assert tuple(value.text for _, value in result.probabilities) == (
        "1",
        *("0" for _ in request.criteria[1:]),
    )
    assert request.input_snapshot_json == snapshot
    assert json.dumps(body) == text


@pytest.mark.parametrize("invalid_request", [None, {}, object()])
def test_request_type_validation_precedes_parsing(monkeypatch, invalid_request):
    def fail(*args, **kwargs):
        raise AssertionError("parser must not be called")

    monkeypatch.setattr(responses, "_parse_response_json", fail)
    with pytest.raises(TypeError, match="ConstructedRequest"):
        responses._validate_response_fields(request=invalid_request, response_json=None)


def test_request_subclass_is_rejected(request_context):
    class RequestSubclass(ConstructedRequest):
        pass

    subclass = RequestSubclass(
        **{
            field.name: getattr(request_context, field.name)
            for field in fields(request_context)
            if field.init
        }
    )
    with pytest.raises(TypeError, match="ConstructedRequest"):
        responses._validate_response_fields(request=subclass, response_json="{")


@pytest.mark.parametrize("name", ["model", "answers"])
def test_missing_root_fields(request_context, body, name):
    del body[name]
    assert_fields_failure(request_context, body, "INVALID", "MISSING_FIELD")


@pytest.mark.parametrize(
    "name,value",
    [("model", None), ("model", 1), ("model", []), ("answers", None), ("answers", [])],
)
def test_wrong_root_field_types(request_context, body, name, value):
    body[name] = value
    assert_fields_failure(request_context, body, "INVALID", "INVALID_FIELD_TYPE")


def test_empty_answer_mapping(request_context, body):
    body["answers"] = {}
    assert_fields_failure(request_context, body, "INVALID", "MISSING_FIELD")


@pytest.mark.parametrize("keep_expected", [False, True])
def test_wrong_and_extra_answer_names(request_context, body, keep_expected):
    answer = body["answers"][request_context.question_name]
    body["answers"] = {"private-unexpected-question": answer}
    if keep_expected:
        body["answers"][request_context.question_name] = answer
    assert_fields_failure(request_context, body, "UNSUPPORTED", "QUESTION_SET_MISMATCH")


@pytest.mark.parametrize("value", [None, [], "answer"])
def test_nonobject_answer(request_context, body, value):
    body["answers"][request_context.question_name] = value
    assert_fields_failure(request_context, body, "INVALID", "INVALID_FIELD_TYPE")


@pytest.mark.parametrize("name", ["type", "choice", "confidence", "probabilities"])
def test_missing_answer_fields(request_context, body, name):
    del body["answers"][request_context.question_name][name]
    assert_fields_failure(request_context, body, "INVALID", "MISSING_FIELD")


@pytest.mark.parametrize(
    "name,value,reason",
    [
        ("type", None, "INVALID_FIELD_TYPE"),
        ("choice", 1, "INVALID_FIELD_TYPE"),
        ("confidence", "0.9", "INVALID_NUMBER"),
        ("confidence", True, "INVALID_NUMBER"),
        ("confidence", None, "INVALID_NUMBER"),
        ("probabilities", [], "INVALID_FIELD_TYPE"),
    ],
)
def test_wrong_answer_field_types(request_context, body, name, value, reason):
    body["answers"][request_context.question_name][name] = value
    assert_fields_failure(request_context, body, "INVALID", reason)


@pytest.mark.parametrize("value", ["typesafe/jev-1.14", "other-model", ""])
def test_exact_root_model_required(request_context, body, value):
    body["model"] = value
    assert_fields_failure(request_context, body, "UNSUPPORTED", "MODEL_MISMATCH")


@pytest.mark.parametrize("value", ["noul", "score", "future-kind", "Choice"])
def test_explicit_choice_kind_required(request_context, body, value):
    body["answers"][request_context.question_name]["type"] = value
    assert_fields_failure(
        request_context, body, "UNSUPPORTED", "ANSWER_KIND_UNSUPPORTED"
    )


def test_unrecognized_selected_label(request_context, body):
    body["answers"][request_context.question_name]["choice"] = "private-unknown-label"
    assert_fields_failure(request_context, body, "UNSUPPORTED", "LABEL_SET_UNSUPPORTED")


def test_missing_probability_label(request_context, body):
    del body["answers"][request_context.question_name]["probabilities"]["OTHER"]
    assert_fields_failure(request_context, body, "INVALID", "INCOMPLETE_DISTRIBUTION")


def test_unexpected_probability_label(request_context, body):
    body["answers"][request_context.question_name]["probabilities"]["unknown"] = None
    assert_fields_failure(request_context, body, "UNSUPPORTED", "LABEL_SET_UNSUPPORTED")


@pytest.mark.parametrize("value", ["conflicting", None, True, 123, [], {"other": 1}])
def test_optional_metadata_remains_uninterpreted(request_context, body, value):
    answer = body["answers"][request_context.question_name]
    body["question_revision"] = value
    answer["question_revision"] = value
    answer["model"] = value
    result = responses._validate_response_fields(
        request=request_context, response_json=json.dumps(body)
    )
    assert result.response_model == request_context.model_version


@pytest.mark.parametrize(
    "metadata,reason",
    [(r'"\ud800"', "INVALID_TEXT_ENCODING"), ('{"x":1,"x":2}', "DUPLICATE_KEY")],
)
def test_uninterpreted_metadata_still_gets_global_parser_checks(
    request_context, body, metadata, reason
):
    body["question_revision"] = "METADATA_TOKEN"
    text = json.dumps(body).replace('"METADATA_TOKEN"', metadata)
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._validate_response_fields(request=request_context, response_json=text)
    assert (caught.value.kind, caught.value.reason) == ("INVALID", reason)


@pytest.mark.parametrize("value", [None, True, "0.5", [], {}, -1, 2])
def test_probability_numeric_validation_is_deferred(request_context, body, value):
    label = request_context.criteria[0][0]
    body["answers"][request_context.question_name]["probabilities"][label] = value
    result = responses._validate_response_fields(
        request=request_context, response_json=json.dumps(body)
    )
    returned = dict(result.probabilities)[label]
    if type(value) is int:
        assert type(returned) is responses._JSONNumber
        assert returned.text == str(value)
    else:
        assert returned == value
        assert type(returned) is type(value)


def test_extreme_tokens_and_out_of_range_confidence_remain_unconverted(
    request_context, body
):
    answer = body["answers"][request_context.question_name]
    answer["confidence"] = "CONFIDENCE_TOKEN"
    answer["probabilities"][request_context.criteria[0][0]] = "PROBABILITY_TOKEN"
    text = json.dumps(body).replace('"CONFIDENCE_TOKEN"', "1e-1000000000")
    text = text.replace('"PROBABILITY_TOKEN"', "9" * 5000)
    result = responses._validate_response_fields(
        request=request_context, response_json=text
    )
    assert result.confidence.text == "1e-1000000000"
    assert result.probabilities[0][1].text == "9" * 5000
    answer["confidence"] = -1
    result = responses._validate_response_fields(
        request=request_context, response_json=json.dumps(body)
    )
    assert result.confidence.text == "-1"


@pytest.mark.parametrize(
    "case,kind,reason",
    [
        ("root-order", "INVALID", "INVALID_FIELD_TYPE"),
        ("answer-order", "INVALID", "INVALID_FIELD_TYPE"),
        ("confidence-before-probabilities", "INVALID", "INVALID_NUMBER"),
        ("field-before-model", "INVALID", "MISSING_FIELD"),
        ("model-before-kind", "UNSUPPORTED", "MODEL_MISMATCH"),
        ("selected-before-completeness", "UNSUPPORTED", "LABEL_SET_UNSUPPORTED"),
        ("unexpected-before-missing-label", "UNSUPPORTED", "LABEL_SET_UNSUPPORTED"),
    ],
)
def test_field_validation_precedence(request_context, body, case, kind, reason):
    answer = body["answers"][request_context.question_name]
    if case == "root-order":
        body["model"] = None
        del body["answers"]
    elif case == "answer-order":
        answer["type"] = None
        del answer["choice"]
    elif case == "confidence-before-probabilities":
        answer["confidence"] = False
        del answer["probabilities"]
    elif case == "field-before-model":
        body["model"] = "wrong"
        del answer["confidence"]
    elif case == "model-before-kind":
        body["model"] = "wrong"
        answer["type"] = "noul"
    elif case == "selected-before-completeness":
        answer["choice"] = "unknown"
        answer["probabilities"] = {}
    else:
        answer["probabilities"] = {"unknown": None}
    assert_fields_failure(request_context, body, kind, reason)


def number_token(text):
    return responses._parse_response_json('{"value":' + text + "}")["value"]


def assert_number_failure(value, kind, reason):
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._convert_unit_number(value)
    assert (caught.value.kind, caught.value.reason) == (kind, reason)


@pytest.mark.parametrize(
    "token,expected",
    [
        ("0", Fraction(0)),
        ("-0", Fraction(0)),
        ("1", Fraction(1)),
        ("0.125", Fraction(1, 8)),
        ("12.5e-2", Fraction(1, 8)),
        ("1e-64", Fraction(1, 10**64)),
        ("0e+64", Fraction(0)),
        ("0e-64", Fraction(0)),
        ("0e+" + "0" * 125, Fraction(0)),
        ("1e-" + "0" * 123 + "64", Fraction(1, 10**64)),
        ("1." + "0" * 63, Fraction(1)),
        ("0." + "1" * 63, Fraction(int("1" * 63), 10**63)),
    ],
)
def test_exact_numbers_and_inclusive_representation_boundaries(token, expected):
    assert responses._convert_unit_number(number_token(token)) == expected


@pytest.mark.parametrize(
    "token",
    [
        "0e+" + "0" * 126,
        "1e-" + "0" * 124 + "64",
        "1." + "0" * 64,
        "9" * 65,
        "0e+65",
        "0e-65",
        "1e1000000000",
        "1e-1000000000",
        "0e-1000000000",
    ],
)
def test_representation_rejection_precedes_all_conversion(monkeypatch, token):
    def forbidden(*args, **kwargs):
        raise AssertionError("conversion must not occur")

    monkeypatch.setattr(responses, "Decimal", forbidden)
    monkeypatch.setattr(responses, "Fraction", forbidden)
    assert_number_failure(
        number_token(token), "UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED"
    )


@pytest.mark.parametrize("token", ["2", "-0.1", "1e64", "-1e64"])
def test_range_rejection_precedes_fraction_conversion(monkeypatch, token):
    def forbidden(*args, **kwargs):
        raise AssertionError("Fraction conversion must not occur")

    monkeypatch.setattr(responses, "Fraction", forbidden)
    assert_number_failure(number_token(token), "INVALID", "INVALID_NUMBER")


@pytest.mark.parametrize("value", ["0.5", True, None, [], {}, 1, 0.5])
def test_only_private_number_tokens_are_converted(value):
    assert_number_failure(value, "INVALID", "INVALID_NUMBER")


def test_conversion_ignores_decimal_arithmetic_context():
    token = number_token("0.1234567890123456789")
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_UP
        context.Emax = 2
        context.Emin = -2
        for signal in context.traps:
            context.traps[signal] = True
        context.clear_flags()
        assert responses._convert_unit_number(token) == Fraction(
            1234567890123456789, 10**19
        )
        assert responses._convert_unit_number(number_token("1e-64")) == Fraction(
            1, 10**64
        )
        assert not any(context.flags.values())


@pytest.mark.parametrize(
    "stage,failure",
    [
        ("Decimal", InvalidOperation()),
        ("Decimal", ValueError("unexpected")),
        ("Decimal", MemoryError()),
        ("Fraction", RuntimeError("unexpected")),
        ("Fraction", MemoryError()),
        ("Fraction", KeyboardInterrupt()),
        ("Fraction", SystemExit()),
    ],
)
def test_unexpected_numeric_conversion_failures_propagate(monkeypatch, stage, failure):
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(responses, stage, fail)
    with pytest.raises(type(failure)) as caught:
        responses._convert_unit_number(number_token("0.5"))
    assert caught.value is failure


def numeric_response_text(
    request, *, probability_tokens=None, confidence="0.9", selected_label=None
):
    body = response_body(request)
    answer = body["answers"][request.question_name]
    if probability_tokens is None:
        probability_tokens = [
            (label, "1" if index == 0 else "0")
            for index, (label, _) in enumerate(request.criteria)
        ]
    if selected_label is not None:
        answer["choice"] = selected_label
    answer["confidence"] = "CONFIDENCE_NUMBER"
    answer["probabilities"] = {
        label: f"PROBABILITY_{index}"
        for index, (label, _) in enumerate(probability_tokens)
    }
    text = json.dumps(body).replace('"CONFIDENCE_NUMBER"', confidence)
    for index, (_, token) in enumerate(probability_tokens):
        text = text.replace(json.dumps(f"PROBABILITY_{index}"), token)
    return text


def probability_pairs(request, first, second):
    tokens = [first, second, *("0" for _ in request.criteria[2:])]
    return [(label, token) for (label, _), token in zip(request.criteria, tokens)]


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_private_validated_response_is_exact_detached_and_immutable(
    request_contexts, kind
):
    request = request_contexts[kind]
    snapshot = request.input_snapshot_json
    text = numeric_response_text(request, confidence="0.1234567890123456789")
    original_text = text
    result = responses._validate_response(request=request, response_json=text)
    assert result.response_model == request.model_version
    assert result.chosen_label == request.criteria[0][0]
    assert result.confidence == Fraction(1234567890123456789, 10**19)
    assert type(result.probabilities) is tuple
    assert all(
        type(pair) is tuple and type(pair[1]) is Fraction
        for pair in result.probabilities
    )
    assert result.probabilities[0][1] == 1
    assert request.input_snapshot_json == snapshot
    assert text == original_text
    with pytest.raises(FrozenInstanceError):
        result.chosen_label = "changed"
    with pytest.raises(TypeError):
        result.probabilities[0][1] = Fraction(0)


@pytest.mark.parametrize(
    "first,second,total",
    [
        ("1", "0", Fraction(1)),
        ("0.99", "0", Fraction(99, 100)),
        ("1", "0.01", Fraction(101, 100)),
        ("0.5", "0.5", Fraction(1)),
    ],
)
def test_distribution_boundaries_and_ties_preserve_values(
    request_context, first, second, total
):
    text = numeric_response_text(
        request_context,
        confidence="0.1",
        probability_tokens=probability_pairs(request_context, first, second),
    )
    result = responses._validate_response(request=request_context, response_json=text)
    assert result.confidence == Fraction(1, 10)
    assert result.probabilities[0][1] == Fraction(first)
    assert result.probabilities[1][1] == Fraction(second)
    assert sum(value for _, value in result.probabilities) == total


def test_selected_maximum_need_not_be_first_criterion(request_context):
    text = numeric_response_text(
        request_context,
        probability_tokens=probability_pairs(request_context, "0.3", "0.7"),
        selected_label=request_context.criteria[1][0],
    )
    result = responses._validate_response(request=request_context, response_json=text)
    assert result.chosen_label == request_context.criteria[1][0]


@pytest.mark.parametrize(
    "first,second,reason",
    [
        ("0.98999999999999999999", "0", "INVALID_DISTRIBUTION_TOTAL"),
        ("1", "0.01000000000000000001", "INVALID_DISTRIBUTION_TOTAL"),
        ("0.4", "0.6", "SELECTED_LABEL_NOT_MAXIMUM"),
        ("0.1", "0.8", "INVALID_DISTRIBUTION_TOTAL"),
    ],
)
def test_distribution_rejections_and_total_before_winner(
    request_context, first, second, reason
):
    text = numeric_response_text(
        request_context,
        probability_tokens=probability_pairs(request_context, first, second),
    )
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._validate_response(request=request_context, response_json=text)
    assert (caught.value.kind, caught.value.reason) == ("INVALID", reason)


@pytest.mark.parametrize(
    "confidence,first,second,kind,reason",
    [
        ("-1", "1e-1000000000", "0", "INVALID", "INVALID_NUMBER"),
        ("0.9", "2", "1e-1000000000", "INVALID", "INVALID_NUMBER"),
        (
            "0.9",
            "1e-1000000000",
            "2",
            "UNSUPPORTED",
            "NUMBER_REPRESENTATION_UNSUPPORTED",
        ),
        ("0.9", "0", '"0.5"', "INVALID", "INVALID_NUMBER"),
    ],
)
def test_numeric_order_precedes_totals_and_ignores_json_order(
    request_context, confidence, first, second, kind, reason
):
    text = numeric_response_text(
        request_context,
        confidence=confidence,
        probability_tokens=list(
            reversed(probability_pairs(request_context, first, second))
        ),
    )
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        responses._validate_response(request=request_context, response_json=text)
    assert (caught.value.kind, caught.value.reason) == (kind, reason)


def test_extreme_metadata_numbers_are_not_converted(monkeypatch, request_context):
    original_decimal = responses.Decimal
    converted_tokens = []

    def tracked_decimal(token):
        converted_tokens.append(token)
        return original_decimal(token)

    monkeypatch.setattr(responses, "Decimal", tracked_decimal)
    text = numeric_response_text(request_context)
    text = text[:-1] + ',"question_revision":1e-1000000000,"extra":' + "9" * 5000 + "}"
    result = responses._validate_response(request=request_context, response_json=text)
    assert result.confidence == Fraction(9, 10)
    assert converted_tokens == [
        "0.9",
        "1",
        *("0" for _ in request_context.criteria[1:]),
    ]


class FractionSubclass(Fraction):
    pass


RELIABILITY_FIELDS = (
    "confidence",
    "margin",
    "min_confidence",
    "min_probability_margin",
)


@pytest.mark.parametrize(
    "values",
    [
        (Fraction(0), Fraction(0), Fraction(0), Fraction(0)),
        (Fraction(1), Fraction(1), Fraction(1), Fraction(1)),
        (Fraction(0), Fraction(1), Fraction(1), Fraction(0)),
        (Fraction(1), Fraction(0), Fraction(0), Fraction(1)),
        (Fraction(1, 10**200), Fraction(1, 3), Fraction(2, 7), Fraction(1, 10**300)),
    ],
)
def test_reliability_independent_exact_values(values):
    assessment = responses.ReliabilityAssessment(*values)
    assert tuple(getattr(assessment, name) for name in RELIABILITY_FIELDS) == values
    assert all(
        getattr(assessment, name) is value
        for name, value in zip(RELIABILITY_FIELDS, values, strict=True)
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("confidence", 1),
        ("margin", True),
        ("min_confidence", 0.5),
        ("min_probability_margin", Decimal("0.5")),
        ("confidence", "private-value"),
        ("margin", None),
        ("min_confidence", FractionSubclass(1, 2)),
    ],
)
def test_reliability_rejects_types_in_construction_and_replacement(name, value):
    original = responses.ReliabilityAssessment(*(Fraction(1, 2) for _ in range(4)))
    inputs = {field: getattr(original, field) for field in RELIABILITY_FIELDS}
    inputs[name] = value
    for construct in (
        lambda: responses.ReliabilityAssessment(**inputs),
        lambda: replace(original, **{name: value}),
    ):
        with pytest.raises(TypeError) as caught:
            construct()
        assert type(caught.value) is TypeError
        assert str(caught.value) == f"{name} must be an exact Fraction."
    assert all(
        getattr(original, field) == Fraction(1, 2) for field in RELIABILITY_FIELDS
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("confidence", Fraction(-1, 10**200)),
        ("margin", Fraction(3, 2)),
        ("min_confidence", Fraction(-1)),
        ("min_probability_margin", Fraction(10**200 + 1, 10**200)),
    ],
)
def test_reliability_rejects_ranges_in_construction_and_replacement(name, value):
    original = responses.ReliabilityAssessment(*(Fraction(1, 2) for _ in range(4)))
    inputs = {field: getattr(original, field) for field in RELIABILITY_FIELDS}
    inputs[name] = value
    for construct in (
        lambda: responses.ReliabilityAssessment(**inputs),
        lambda: replace(original, **{name: value}),
    ):
        with pytest.raises(ValueError) as caught:
            construct()
        assert type(caught.value) is ValueError
        assert str(caught.value) == f"{name} must be within [0, 1]."
    assert all(
        getattr(original, field) == Fraction(1, 2) for field in RELIABILITY_FIELDS
    )


@pytest.mark.parametrize(
    "earlier,later", list(zip(RELIABILITY_FIELDS, RELIABILITY_FIELDS[1:]))
)
def test_reliability_completes_each_field_before_the_next(earlier, later):
    inputs = dict.fromkeys(RELIABILITY_FIELDS, Fraction(1, 2))
    inputs[earlier] = Fraction(-1, 2)
    inputs[later] = None
    with pytest.raises(ValueError) as caught:
        responses.ReliabilityAssessment(**inputs)
    assert type(caught.value) is ValueError
    assert str(caught.value) == f"{earlier} must be within [0, 1]."


@pytest.mark.parametrize(
    "confidence,margin,expected",
    [
        (Fraction(4, 5), Fraction(2, 5), (True, True, True)),
        (Fraction(4, 5), Fraction(1, 5), (True, False, False)),
        (Fraction(3, 5), Fraction(2, 5), (False, True, False)),
        (Fraction(3, 5), Fraction(1, 5), (False, False, False)),
    ],
)
def test_reliability_independent_comparison_outcomes(confidence, margin, expected):
    assessment = responses.ReliabilityAssessment(
        confidence, margin, Fraction(7, 10), Fraction(3, 10)
    )
    assert (
        assessment.confidence_passes,
        assessment.margin_passes,
        assessment.reliable,
    ) == expected
    assert all(
        type(getattr(assessment, name)) is bool
        for name in ("confidence_passes", "margin_passes", "reliable")
    )


@pytest.mark.parametrize("offset,passes", [(-1, False), (0, True), (1, True)])
def test_reliability_exact_threshold_boundaries(offset, passes):
    delta = Fraction(offset, 10**200)
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_UP
        assessment = responses.ReliabilityAssessment(
            Fraction(7, 10) + delta,
            Fraction(3, 10) + delta,
            Fraction(7, 10),
            Fraction(3, 10),
        )
        assert assessment.confidence_passes is passes
        assert assessment.margin_passes is passes
        assert assessment.reliable is passes


@pytest.mark.parametrize(
    "minimum,passes", [(Fraction(0), True), (Fraction(1, 10**200), False)]
)
def test_reliability_zero_margin(minimum, passes):
    assessment = responses.ReliabilityAssessment(
        Fraction(1), Fraction(0), Fraction(1), minimum
    )
    assert assessment.confidence_passes is True
    assert assessment.margin_passes is passes
    assert assessment.reliable is passes


@pytest.mark.parametrize("name", RELIABILITY_FIELDS)
def test_reliability_initialization_fields_are_frozen(name):
    assessment = responses.ReliabilityAssessment(*(Fraction(1, 2) for _ in range(4)))
    with pytest.raises(FrozenInstanceError):
        setattr(assessment, name, Fraction(0))


@pytest.mark.parametrize("name", ["confidence_passes", "margin_passes", "reliable"])
def test_reliability_comparison_properties_are_read_only_and_not_inputs(name):
    assessment = responses.ReliabilityAssessment(*(Fraction(1, 2) for _ in range(4)))
    descriptor = getattr(responses.ReliabilityAssessment, name)
    assert isinstance(descriptor, property)
    assert descriptor.fset is None
    with pytest.raises((AttributeError, TypeError)):
        setattr(assessment, name, False)
    with pytest.raises(TypeError):
        responses.ReliabilityAssessment(
            *(Fraction(1, 2) for _ in range(4)), **{name: False}
        )
    assert getattr(assessment, name) is True


def test_reliability_shape_and_suppressed_generated_representation():
    assessment = responses.ReliabilityAssessment(*(Fraction(1, 2) for _ in range(4)))
    assert tuple(field.name for field in fields(assessment)) == RELIABILITY_FIELDS
    assert all(field.init for field in fields(assessment))
    assert responses.ReliabilityAssessment.__slots__ == RELIABILITY_FIELDS
    assert not hasattr(assessment, "__dict__")
    assert responses.ReliabilityAssessment.__repr__ is object.__repr__
    assert "confidence=" not in repr(assessment)


def test_reliability_replacement_recalculates_without_changing_original():
    original = responses.ReliabilityAssessment(
        Fraction(4, 5), Fraction(1, 5), Fraction(7, 10), Fraction(3, 10)
    )
    changed = replace(original, confidence=Fraction(3, 5), margin=Fraction(2, 5))
    passing = replace(changed, min_confidence=Fraction(3, 5))
    failing = replace(passing, min_probability_margin=Fraction(1, 2))
    assert (original.confidence_passes, original.margin_passes) == (True, False)
    assert (changed.confidence_passes, changed.margin_passes) == (False, True)
    assert passing.reliable is True
    assert failing.reliable is False
    assert tuple(getattr(original, name) for name in RELIABILITY_FIELDS) == (
        Fraction(4, 5),
        Fraction(1, 5),
        Fraction(7, 10),
        Fraction(3, 10),
    )


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_complete_interpretation_retains_exact_material(request_contexts, kind):
    request = request_contexts[kind]
    body = response_body(request)
    answer = body["answers"][request.question_name]
    answer["probabilities"] = dict(reversed(list(answer["probabilities"].items())))
    text = " \n" + json.dumps(dict(reversed(list(body.items()))), indent=3) + "\t"
    result = responses.interpret_semantic_response(
        request=request, response_json=text, settings=Settings()
    )
    direct = responses.InterpretedChoice(
        request, text, Fraction(7, 10), Fraction(3, 10)
    )
    assert result == direct
    assert result.request is request
    assert result.response_json is text
    assert result.response_model == request.model_version
    assert result.chosen_label == request.criteria[0][0]
    assert result.probabilities == tuple(
        (label, Fraction(index == 0))
        for index, (label, _) in enumerate(request.criteria)
    )
    assert result.min_confidence == Fraction(7, 10)
    assert result.min_probability_margin == Fraction(3, 10)
    assert result.probability_total == result.winning_probability == Fraction(1)
    assert result.reliability == responses.ReliabilityAssessment(
        Fraction(9, 10), Fraction(1), Fraction(7, 10), Fraction(3, 10)
    )
    assert result.reliability.reliable is True
    assert result.interpretation_revision == "j1-j2-choice-v1"


@pytest.mark.parametrize(
    "confidence,first,second,minimum,expected_margin,expected_checks",
    [
        ("0.70", "0.65", "0.35", 0.30, Fraction(3, 10), (True, True)),
        ("0.69", "0.65", "0.35", 0.30, Fraction(3, 10), (False, True)),
        ("0.99", "0.64", "0.36", 0.30, Fraction(7, 25), (True, False)),
        ("0.70", "0.65", "0.35", 0.30000000000000004, Fraction(3, 10), (True, False)),
        ("0.90", "0.65", "0.34", 0.30, Fraction(31, 100), (True, True)),
        ("0.90", "0.66", "0.35", 0.30, Fraction(31, 100), (True, True)),
    ],
)
def test_interpretation_exact_margin_and_thresholds(
    request_context,
    confidence,
    first,
    second,
    minimum,
    expected_margin,
    expected_checks,
):
    text = numeric_response_text(
        request_context,
        confidence=confidence,
        probability_tokens=probability_pairs(request_context, first, second),
    )
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_UP
        result = responses.interpret_semantic_response(
            request=request_context,
            response_json=text,
            settings=Settings(jev_min_probability_margin=minimum),
        )
        assert result.reliability.margin == expected_margin
        assert result.reliability.confidence == Fraction(confidence)
        assert result.min_probability_margin == Fraction(str(minimum))
        assert result.probability_total == Fraction(first) + Fraction(second)
        assert result.winning_probability == Fraction(first)
        assert (
            result.reliability.confidence_passes,
            result.reliability.margin_passes,
        ) == expected_checks
        assert result.reliability.reliable is all(expected_checks)


@pytest.mark.parametrize(
    "selected_index,minimum,passes", [(0, 0.0, True), (1, 0.0, True), (1, 0.3, False)]
)
def test_interpretation_top_ties_count_labels_separately(
    request_context, selected_index, minimum, passes
):
    tokens = probability_pairs(request_context, "0.45", "0.45")
    tokens[2] = (tokens[2][0], "0.10")
    result = responses.interpret_semantic_response(
        request=request_context,
        response_json=numeric_response_text(
            request_context,
            probability_tokens=tokens,
            selected_label=tokens[selected_index][0],
        ),
        settings=Settings(jev_min_probability_margin=minimum),
    )
    assert result.winning_probability == Fraction(9, 20)
    assert result.reliability.margin == 0
    assert result.reliability.reliable is passes


class FloatSubclass(float):
    pass


@pytest.mark.parametrize(
    "name,value,exception",
    [
        ("jev_min_confidence", 1, TypeError),
        ("jev_min_probability_margin", True, TypeError),
        ("jev_min_confidence", "private-value", TypeError),
        ("jev_min_probability_margin", Decimal("0.3"), TypeError),
        ("jev_min_confidence", FloatSubclass(0.7), TypeError),
        ("jev_min_probability_margin", None, TypeError),
        ("jev_min_confidence", float("nan"), ValueError),
        ("jev_min_probability_margin", float("inf"), ValueError),
        ("jev_min_confidence", float("-inf"), ValueError),
        ("jev_min_probability_margin", -0.1, ValueError),
        ("jev_min_confidence", 1.1, ValueError),
    ],
)
def test_bypassed_settings_thresholds_precede_response(
    request_context, name, value, exception
):
    settings = Settings.model_construct(**{name: value})
    with pytest.raises(exception) as caught:
        responses.interpret_semantic_response(
            request=request_context, response_json=None, settings=settings
        )
    assert type(caught.value) is exception
    suffix = (
        "must be a built-in float."
        if exception is TypeError
        else "must be finite and within [0, 1]."
    )
    assert str(caught.value) == f"{name} {suffix}"


def test_public_programmer_argument_order(request_context):
    class SettingsSubclass(Settings):
        pass

    class RequestSubclass(ConstructedRequest):
        pass

    subclass_request = RequestSubclass(
        **{
            field.name: getattr(request_context, field.name)
            for field in fields(request_context)
            if field.init
        }
    )
    for request in (None, {}, subclass_request):
        with pytest.raises(TypeError, match="Request must be a ConstructedRequest"):
            responses.interpret_semantic_response(
                request=request, response_json=object(), settings=None
            )
    for settings in (None, {}, SettingsSubclass()):
        with pytest.raises(TypeError, match="Settings must be a Settings instance"):
            responses.interpret_semantic_response(
                request=request_context, response_json=object(), settings=settings
            )
    with pytest.raises(ValueError, match="jev_min_confidence must be finite"):
        responses.interpret_semantic_response(
            request=request_context,
            response_json="{",
            settings=Settings.model_construct(
                jev_min_confidence=-0.1, jev_min_probability_margin=None
            ),
        )
    with pytest.raises(
        TypeError, match="jev_min_probability_margin must be a built-in"
    ):
        responses.interpret_semantic_response(
            request=request_context,
            response_json=object(),
            settings=Settings.model_construct(jev_min_probability_margin=False),
        )


@pytest.mark.parametrize("text", [False, {}, StringSubclass("{}")])
def test_interpretation_response_exact_type(request_context, text):
    for construct in (
        lambda: responses.interpret_semantic_response(
            request=request_context, response_json=text, settings=Settings()
        ),
        lambda: responses.InterpretedChoice(
            request_context, text, Fraction(0), Fraction(0)
        ),
    ):
        with pytest.raises(
            TypeError, match="Response must be built-in string text or None"
        ):
            construct()


@pytest.mark.parametrize(
    "request_invalid,confidence,margin,exception,message",
    [
        (True, None, None, TypeError, "Request must be a ConstructedRequest."),
        (
            False,
            None,
            Fraction(-1),
            TypeError,
            "min_confidence must be an exact Fraction.",
        ),
        (
            False,
            Fraction(-1),
            None,
            ValueError,
            "min_confidence must be within [0, 1].",
        ),
        (
            False,
            Fraction(0),
            FractionSubclass(0),
            TypeError,
            "min_probability_margin must be an exact Fraction.",
        ),
        (
            False,
            Fraction(0),
            Fraction(2),
            ValueError,
            "min_probability_margin must be within [0, 1].",
        ),
    ],
)
def test_direct_interpretation_argument_order(
    request_context, request_invalid, confidence, margin, exception, message
):
    with pytest.raises(exception) as caught:
        responses.InterpretedChoice(
            None if request_invalid else request_context, None, confidence, margin
        )
    assert type(caught.value) is exception
    assert str(caught.value) == message


@pytest.mark.parametrize(
    "text,kind,reason",
    [
        (None, "MISSING", "MISSING_RESPONSE"),
        ("{", "INVALID", "INVALID_JSON"),
        ("unsupported", "UNSUPPORTED", "MODEL_MISMATCH"),
    ],
)
def test_public_and_direct_response_failures_agree(request_context, text, kind, reason):
    if text == "unsupported":
        body = response_body(request_context)
        body["model"] = "wrong"
        text = json.dumps(body)
    for construct in (
        lambda: responses.interpret_semantic_response(
            request=request_context, response_json=text, settings=Settings()
        ),
        lambda: responses.InterpretedChoice(
            request_context, text, Fraction(7, 10), Fraction(3, 10)
        ),
    ):
        with pytest.raises(responses.ResponseInterpretationError) as caught:
            construct()
        assert (caught.value.kind, caught.value.reason) == (kind, reason)


def test_settings_access_is_limited_and_normally_converted_inputs_work(
    monkeypatch, request_context
):
    settings = Settings(jev_min_confidence="0.5", jev_min_probability_margin=0)
    accesses = []
    original_getattribute = Settings.__getattribute__

    def guarded_getattribute(self, name):
        if name not in ("jev_min_confidence", "jev_min_probability_margin"):
            raise AssertionError("Unapproved Settings access")
        accesses.append(name)
        return original_getattribute(self, name)

    monkeypatch.setattr(Settings, "__getattribute__", guarded_getattribute)
    result = responses.interpret_semantic_response(
        request=request_context,
        response_json=numeric_response_text(request_context),
        settings=settings,
    )
    assert accesses == ["jev_min_confidence", "jev_min_probability_margin"]
    assert result.min_confidence == Fraction(1, 2)
    assert result.min_probability_margin == 0
    for value in (result, result.reliability):
        assert not hasattr(value, "__dict__")
        assert all(
            getattr(value, field.name) is not settings for field in fields(value)
        )
        assert not any(
            "key" in field.name or "settings" in field.name for field in fields(value)
        )


@pytest.mark.parametrize(
    "label",
    [category.value for category in ReimbursementCategory]
    + ["OTHER", "INSUFFICIENT_INFORMATION", "MIXED_ITEMS"],
)
def test_j1_comparison_facts_are_independent_of_reliability(request_context, label):
    tokens = [
        (name, "1" if name == label else "0") for name, _ in request_context.criteria
    ]
    result = responses.interpret_semantic_response(
        request=request_context,
        response_json=numeric_response_text(
            request_context,
            confidence="0",
            probability_tokens=tokens,
            selected_label=label,
        ),
        settings=Settings(),
    )
    expected = next(
        (category for category in ReimbursementCategory if category.value == label),
        None,
    )
    assert result.covered_category is expected
    assert result.matches_selected_category is (
        None if expected is None else expected == request_context.selected_category
    )
    assert result.reliability.reliable is False


@pytest.mark.parametrize("label", ["SUPPORTED", "UNRELATED", "UNCLEAR", "INCONSISTENT"])
def test_j2_labels_need_no_prior_j1_or_current_status(request_contexts, label):
    request = request_contexts["J2"]
    request = replace(request, anchor=replace(request.anchor, status="CANCELLED"))
    tokens = [(name, "1" if name == label else "0") for name, _ in request.criteria]
    result = responses.interpret_semantic_response(
        request=request,
        response_json=numeric_response_text(
            request, probability_tokens=tokens, selected_label=label
        ),
        settings=Settings(),
    )
    assert result.chosen_label == label
    assert result.reliability.reliable is True
    assert result.covered_category is result.matches_selected_category is None
    if label == "UNCLEAR":
        unreliable = replace(result, min_confidence=Fraction(1))
        assert unreliable.chosen_label == "UNCLEAR"
        assert unreliable.reliability.reliable is False


def test_interpreted_choice_replacement_and_single_validation_path(
    monkeypatch, request_contexts
):
    calls = []
    original_validate = responses._validate_response

    def tracked_validate(**kwargs):
        calls.append(kwargs)
        return original_validate(**kwargs)

    monkeypatch.setattr(responses, "_validate_response", tracked_validate)
    request = request_contexts["J1"]
    text = numeric_response_text(request)
    original = responses.interpret_semantic_response(
        request=request, response_json=text, settings=Settings()
    )
    direct = responses.InterpretedChoice(
        request, text, Fraction(7, 10), Fraction(3, 10)
    )
    stricter = replace(original, min_confidence=Fraction(1))
    changed_text = numeric_response_text(
        request,
        probability_tokens=probability_pairs(request, "0.2", "0.8"),
        selected_label=request.criteria[1][0],
        confidence="0.8",
    )
    changed_response = replace(original, response_json=changed_text)
    stricter_margin = replace(changed_response, min_probability_margin=Fraction(1))
    changed_request = replace(
        original,
        request=replace(request, selected_category=ReimbursementCategory.SMARTPHONE),
    )
    j2_request = request_contexts["J2"]
    changed_question = replace(
        original, request=j2_request, response_json=numeric_response_text(j2_request)
    )
    assert len(calls) == 7
    assert direct == original
    assert stricter.reliability.reliable is False
    assert stricter.reliability is not original.reliability
    assert stricter_margin.reliability is not original.reliability
    assert stricter_margin.reliability.min_probability_margin == Fraction(1)
    assert stricter_margin.reliability.reliable is False
    assert changed_response.chosen_label == request.criteria[1][0]
    assert changed_response.reliability.confidence == Fraction(4, 5)
    assert changed_response.reliability.margin == Fraction(3, 5)
    assert changed_response.winning_probability == Fraction(4, 5)
    assert changed_response.covered_category is ReimbursementCategory.SMARTPHONE
    assert changed_response.matches_selected_category is False
    assert changed_request.matches_selected_category is False
    assert changed_question.chosen_label == "SUPPORTED"
    assert (
        changed_question.covered_category
        is changed_question.matches_selected_category
        is None
    )
    assert original.response_json is text
    assert original.request is request
    assert original.matches_selected_category is True
    assert original.reliability.reliable is True
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        replace(original, request=j2_request)
    assert caught.value.reason == "QUESTION_SET_MISMATCH"
    with pytest.raises(responses.ResponseInterpretationError) as caught:
        replace(original, response_json="{")
    assert caught.value.reason == "INVALID_JSON"
    with pytest.raises(ValueError, match="min_confidence must be within"):
        replace(original, min_confidence=Fraction(-1))


@pytest.mark.parametrize(
    "name",
    [
        "response_model",
        "chosen_label",
        "probabilities",
        "reliability",
        "interpretation_revision",
    ],
)
def test_interpretation_derived_fields_are_protected(request_context, name):
    inputs = dict(
        request=request_context,
        response_json=numeric_response_text(request_context),
        min_confidence=Fraction(0),
        min_probability_margin=Fraction(0),
    )
    result = responses.InterpretedChoice(**inputs)
    with pytest.raises(TypeError):
        responses.InterpretedChoice(**inputs, **{name: None})
    with pytest.raises(ValueError):
        replace(result, **{name: None})
    with pytest.raises(FrozenInstanceError):
        setattr(result, name, None)


def test_interpreted_choice_immutable_shape_and_direct_fraction_limits(request_context):
    result = responses.InterpretedChoice(
        request_context,
        numeric_response_text(request_context),
        Fraction(1, 10**200),
        Fraction(1, 10**300),
    )
    assert result.reliability.reliable is True
    assert not hasattr(result, "__dict__")
    assert responses.InterpretedChoice.__repr__ is object.__repr__
    assert tuple(field.name for field in fields(result) if field.init) == (
        "request",
        "response_json",
        "min_confidence",
        "min_probability_margin",
    )
    assert responses.InterpretedChoice.__slots__ == tuple(
        field.name for field in fields(result)
    )
    for name in (
        "request",
        "response_json",
        "min_confidence",
        "min_probability_margin",
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(result, name, None)
    for name in (
        "probability_total",
        "winning_probability",
        "covered_category",
        "matches_selected_category",
    ):
        assert getattr(responses.InterpretedChoice, name).fset is None
        with pytest.raises((AttributeError, TypeError)):
            setattr(result, name, None)
    with pytest.raises(TypeError):
        result.probabilities[0] = ("changed", Fraction(0))
