"""Integrated historical findings from persisted fixtures, without provider calls."""

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from decimal import localcontext
from fractions import Fraction

import pytest
from test_historical_j1_reader import record, seed, snapshot
from test_historical_j1_selection import opaque, revise
from test_revision_context import NOW, payload

import expense_approval._historical_j1_resolver as resolver
from expense_approval import semantic_requests
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evidence import encode_raw_evidence
from expense_approval.historical_j1 import (
    J1HistoryOutcome as Outcome,
)
from expense_approval.historical_j1 import (
    J1HistoryReason as Reason,
)
from expense_approval.historical_j1 import (
    MalformedHistoricalJ1History,
    TargetAnchorConflict,
    resolve_historical_j1,
)
from expense_approval.semantic_responses import (
    _FAILURE_REASONS,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "historical-j1-resolver.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def body(request, label="WELLNESS", confidence=0.7):
    probabilities = dict.fromkeys(dict(request.criteria), 0)
    probabilities[label] = 0.65
    probabilities[next(name for name in probabilities if name != label)] = 0.35
    return {
        "model": request.model_version,
        "answers": {
            request.question_name: {
                "type": "choice",
                "choice": label,
                "confidence": confidence,
                "probabilities": probabilities,
            }
        },
    }


def complete(connection, request, *, text=None, **changes):
    return record(
        connection,
        request,
        completed_at=(NOW + timedelta(seconds=2)).isoformat(),
        response_json=json.dumps(body(request)) if text is None else text,
        **changes,
    )


def resolve(connection, request, settings=None):
    return resolve_historical_j1(
        connection,
        target=request.anchor,
        settings=Settings() if settings is None else settings,
    )


def assert_result(result, reason, *, selected=True, flags=(False, False, False)):
    assert result.reason_code is reason
    assert (result.selected_evaluation_id is not None) is selected
    assert (result.source_anchor is not None) is selected
    assert bool(result.evidence_interval) is selected
    assert (
        result.historically_applicable,
        result.reuse_eligible,
        result.satisfies_j2_prerequisite,
    ) == flags
    assert (result.interpreted_result is not None) is flags[0]


@pytest.mark.parametrize(
    "label",
    [
        "WELLNESS",
        "SMARTPHONE",
        "BROADBAND",
        "MOBILE_BILL",
        "BUSINESS_HOTEL",
        "BUSINESS_TRANSPORT",
        "OTHER",
        "INSUFFICIENT_INFORMATION",
        "MIXED_ITEMS",
    ],
)
@pytest.mark.parametrize("confidence", [0.7, 0.69])
def test_all_labels_three_findings_and_original_provenance(
    connection, label, confidence
):
    source = seed(connection)
    with write_transaction(connection):
        text = json.dumps(body(source, label, confidence))
        evaluation_id = complete(connection, source, text=text)
        middle = revise(connection, source)
        target = revise(connection, middle, employee_justification="Latest purpose")
        result = resolve(connection, target)
        covered = label not in ("OTHER", "INSUFFICIENT_INFORMATION", "MIXED_ITEMS")
        reliable = confidence == 0.7
        match = label == "WELLNESS"
        reason = (
            Reason.UNRELIABLE
            if not reliable
            else Reason.RELIABLE_NON_COVERED
            if not covered
            else Reason.RELIABLE_CATEGORY_MATCH
            if match
            else Reason.RELIABLE_CATEGORY_MISMATCH
        )
        assert_result(result, reason, flags=(True, reliable, reliable and match))
        assert result.outcome is Outcome.RESOLVED
        assert result.selected_evaluation_id == evaluation_id
        assert result.source_anchor == source.anchor
        assert result.target_anchor == target.anchor
        assert result.interpreted_result.request == source
        assert result.interpreted_result.response_json == text
        assert [ref.revision_id for ref in result.evidence_interval] == [
            source.anchor.revision_id,
            middle.anchor.revision_id,
            target.anchor.revision_id,
        ]


def test_effective_threshold_tightening_loosening_inclusive_and_exact(connection):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source)
        before = snapshot(connection)
        for confidence, margin, reliable in [
            (0.7, 0.3, True),
            (0.7000000000000001, 0.3, False),
            (0.7, 0.30000000000000004, False),
            (0.6, 0.2, True),
        ]:
            with localcontext() as context:
                context.prec = 2
                result = resolve(
                    connection,
                    source,
                    Settings(
                        jev_min_confidence=confidence, jev_min_probability_margin=margin
                    ),
                )
            assert_result(
                result,
                Reason.RELIABLE_CATEGORY_MATCH if reliable else Reason.UNRELIABLE,
                flags=(True, reliable, reliable),
            )
            assert result.min_confidence == Fraction(str(confidence))
            assert result.min_probability_margin == Fraction(str(margin))
            assert result.interpreted_result.reliability.confidence == Fraction(7, 10)
            assert result.interpreted_result.reliability.margin == Fraction(3, 10)
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "case,reason,selected",
    [
        ("empty", Reason.NO_CANDIDATE, False),
        ("change-back", Reason.NO_CONTINUOUS_CANDIDATE, False),
        ("barrier", Reason.NO_CONTINUOUS_CANDIDATE, False),
        ("target", Reason.TARGET_EVIDENCE_UNSUPPORTED, False),
        ("snapshot", Reason.REQUEST_SNAPSHOT_UNSUPPORTED, True),
        ("interval", Reason.CONTINUITY_UNPROVABLE, True),
    ],
)
def test_unselected_and_unsupported_f2_results(connection, case, reason, selected):
    source = seed(connection)
    with write_transaction(connection):
        if case != "empty":
            complete(
                connection,
                source,
                input_snapshot_json='{"format":"future"}'
                if case == "snapshot"
                else source.input_snapshot_json,
            )
        middle = revise(
            connection,
            source,
            invoice_item_name="Phone" if case == "change-back" else "Running shoes",
            action="CATEGORY_RESPONSE" if case == "barrier" else "ORDINARY_CORRECTION",
        )
        target = revise(connection, middle)
        if case in ("target", "interval"):
            opaque(connection, target if case == "target" else middle)
        result = resolve(connection, target)
        assert_result(result, reason, selected=selected)
        assert result.outcome is (
            Outcome.UNSUPPORTED_EVIDENCE
            if case in ("target", "snapshot", "interval")
            else Outcome.NO_APPLICABLE_RESULT
        )
        assert result.min_confidence == Fraction(7, 10)
        assert result.min_probability_margin == Fraction(3, 10)


@pytest.mark.parametrize("field", ["model", "revision", "both"])
def test_known_different_profile_is_incompatible_without_equivalence_or_fallback(
    connection, field
):
    source = seed(connection)
    value = json.loads(source.input_snapshot_json)
    changes = {}
    if field in ("model", "both"):
        value["request"]["model"] = changes["model_version"] = "historical-model"
    if field in ("revision", "both"):
        value["question_revision"] = changes["question_revision"] = (
            "historical-question"
        )
    with write_transaction(connection):
        complete(connection, source, evaluation_id="older")
        complete(
            connection,
            source,
            evaluation_id="selected",
            started_at=(NOW + timedelta(seconds=1)).isoformat(),
            input_snapshot_json=json.dumps(value),
            **changes,
        )
        result = resolve(connection, source)
        assert_result(result, Reason.INCOMPATIBLE_PROFILE)
        assert result.selected_evaluation_id == "selected"


def change_definition(request, field):
    value = json.loads(request.input_snapshot_json)
    question = value["request"]["questions"][request.question_name]
    if field == "instructions":
        question["instructions"] += " Changed."
    elif field == "question-name":
        value["request"]["questions"] = {"different": question}
    elif field == "category-text":
        question["criteria"]["WELLNESS"] += " Changed."
    elif field == "category-order":
        question["criteria"] = dict(reversed(tuple(question["criteria"].items())))
    elif field == "state":
        value["request"]["state"]["extra"] = "unexpected"
    return json.dumps(value)


@pytest.mark.parametrize(
    "field",
    ["instructions", "question-name", "category-text", "category-order", "state"],
)
@pytest.mark.parametrize("location", ["selected", "older", "excluded"])
def test_fixed_profile_contradictions_raise_across_entire_scope(
    connection, field, location
):
    source = seed(connection)
    with write_transaction(connection):
        complete(
            connection, source, input_snapshot_json=change_definition(source, field)
        )
        target = source
        if location == "older":
            complete(
                connection, source, started_at=(NOW + timedelta(seconds=1)).isoformat()
            )
        elif location == "excluded":
            target = revise(connection, source, invoice_item_name="Phone")
            complete(connection, target)
        with pytest.raises(MalformedHistoricalJ1History):
            resolve(connection, target)


@pytest.mark.parametrize(
    "text", ["{}", '{"format":"jev-evaluation-input","version":99}']
)
def test_unknown_snapshot_is_unsupported_and_precedes_role_completion(connection, text):
    source = seed(connection)
    terminal = replace(source, anchor=replace(source.anchor, status="PROCESSABLE"))
    with write_transaction(connection):
        record(connection, terminal, input_snapshot_json=text)
        assert_result(resolve(connection, source), Reason.REQUEST_SNAPSHOT_UNSUPPORTED)


@pytest.mark.parametrize(
    "status",
    [
        None,
        "NEED_INFO",
        "HUMAN_REVIEW",
        "PROCESSABLE",
        "CANCELLED",
        "POLICY_RESTRICTION",
    ],
)
def test_source_lifecycle_assertions_and_terminal_target_descriptive_result(
    connection, status
):
    source = seed(connection)
    historical = replace(
        source, anchor=replace(source.anchor, status=status, state_version=2)
    )
    with write_transaction(connection):
        complete(connection, historical, write_disposition="APPLIED")
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=6 WHERE claim_id=?",
            (source.anchor.claim_id,),
        )
        target = replace(
            source, anchor=replace(source.anchor, status="CANCELLED", state_version=6)
        )
        result = resolve(connection, target)
        eligible = status in (None, "NEED_INFO", "HUMAN_REVIEW")
        assert_result(
            result,
            Reason.RELIABLE_CATEGORY_MATCH
            if eligible
            else Reason.INELIGIBLE_SOURCE_STATE,
            flags=(eligible, eligible, eligible),
        )
        assert result.source_anchor == historical.anchor
        assert result.target_anchor == target.anchor


@pytest.mark.parametrize(
    "case,reason",
    [
        ("pending", Reason.SELECTED_PENDING),
        ("failure", Reason.SELECTED_TECHNICAL_FAILURE),
        ("diagnostic", Reason.INELIGIBLE_DISPOSITION),
        ("stale", Reason.SELECTED_STALE),
        ("invalid", Reason.MISSING_FIELD),
    ],
)
def test_selected_unsuccessful_attempt_blocks_older_success(connection, case, reason):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source, evaluation_id="older")
        kwargs = {
            "evaluation_id": "selected",
            "started_at": (NOW + timedelta(seconds=1)).isoformat(),
        }
        if case == "pending":
            record(connection, source, **kwargs)
        elif case == "failure":
            record(
                connection,
                source,
                completed_at=(NOW + timedelta(seconds=2)).isoformat(),
                error_json='{"code":"TIMEOUT"}',
                **kwargs,
            )
        else:
            complete(
                connection,
                source,
                text="{}" if case == "invalid" else None,
                write_disposition="DIAGNOSTIC"
                if case == "diagnostic"
                else "STALE"
                if case == "stale"
                else None,
                **kwargs,
            )
        target = revise(connection, source)
        result = resolve(connection, target)
        assert_result(result, reason)
        assert result.selected_evaluation_id == "selected"


def test_selected_unreliable_result_remains_applicable_without_reliable_fallback(
    connection,
):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source, evaluation_id="older")
        complete(
            connection,
            source,
            evaluation_id="selected",
            started_at=(NOW + timedelta(seconds=1)).isoformat(),
            text=json.dumps(body(source, "OTHER", confidence=0.69)),
        )
        result = resolve(connection, source)
        assert_result(result, Reason.UNRELIABLE, flags=(True, False, False))
        assert result.selected_evaluation_id == "selected"
        assert result.interpreted_result.chosen_label == "OTHER"


@pytest.mark.parametrize(
    "disposition,reason",
    [
        ("DIAGNOSTIC", Reason.INELIGIBLE_DISPOSITION),
        ("STALE", Reason.SELECTED_STALE),
    ],
)
def test_historical_disposition_precedes_failure_content(
    connection, disposition, reason
):
    source = seed(connection)
    with write_transaction(connection):
        record(
            connection,
            source,
            completed_at=NOW.isoformat(),
            error_json='{"code":"TIMEOUT"}',
            write_disposition=disposition,
        )
        assert_result(resolve(connection, source), reason)


@pytest.mark.parametrize(
    "preceding,expected",
    [
        ("continuity", Reason.CONTINUITY_UNPROVABLE),
        ("profile", Reason.INCOMPATIBLE_PROFILE),
        ("source", Reason.INELIGIBLE_SOURCE_STATE),
    ],
)
def test_required_checks_and_source_role_precede_technical_failure(
    connection, preceding, expected
):
    source = seed(connection)
    historical = (
        replace(source, anchor=replace(source.anchor, status="PROCESSABLE"))
        if preceding == "source"
        else source
    )
    value = json.loads(historical.input_snapshot_json)
    changes = {}
    if preceding == "profile":
        value["request"]["model"] = changes["model_version"] = "old-model"
    with write_transaction(connection):
        record(
            connection,
            historical,
            input_snapshot_json=json.dumps(value),
            completed_at=NOW.isoformat(),
            error_json='{"code":"TIMEOUT"}',
            **changes,
        )
        target = revise(connection, source)
        if preceding == "continuity":
            opaque(connection, source)
        assert_result(resolve(connection, target), expected)


def response_error_text(request, reason):
    value = body(request)
    answer = value["answers"][request.question_name]
    if reason == "MISSING_RESPONSE":
        return " "
    if reason == "INVALID_JSON":
        return "{"
    if reason == "DUPLICATE_KEY":
        return '{"a":1,"a":2}'
    if reason == "INVALID_TEXT_ENCODING":
        return '{"x":"\\ud800"}'
    if reason == "INVALID_STRUCTURE":
        return "[]"
    if reason == "MISSING_FIELD":
        return "{}"
    if reason == "INVALID_FIELD_TYPE":
        value["answers"] = []
    elif reason == "ERROR_PAYLOAD":
        value["error"] = "provider detail"
    elif reason == "INVALID_NUMBER":
        answer["confidence"] = True
    elif reason == "INCOMPLETE_DISTRIBUTION":
        del answer["probabilities"]["MIXED_ITEMS"]
    elif reason == "INVALID_DISTRIBUTION_TOTAL":
        answer["probabilities"]["WELLNESS"] = 0.1
    elif reason == "SELECTED_LABEL_NOT_MAXIMUM":
        answer["choice"] = "SMARTPHONE"
    elif reason == "QUESTION_SET_MISMATCH":
        value["answers"]["extra"] = answer
    elif reason == "ANSWER_KIND_UNSUPPORTED":
        answer["type"] = "score"
    elif reason == "LABEL_SET_UNSUPPORTED":
        answer["choice"] = "UNKNOWN"
    elif reason == "MODEL_MISMATCH":
        value["model"] = "different-model"
    elif reason == "NUMBER_REPRESENTATION_UNSUPPORTED":
        return json.dumps(value).replace('"confidence": 0.7', '"confidence": 1e-65')
    return json.dumps(value)


@pytest.mark.parametrize(
    "kind,reason",
    [
        (kind, reason)
        for kind, reasons in _FAILURE_REASONS.items()
        for reason in sorted(reasons)
    ],
)
def test_all_f4_reasons_from_existing_interpreter_preserved_verbatim(
    connection, kind, reason
):
    source = seed(connection)
    text = response_error_text(source, reason)
    with write_transaction(connection):
        # Fixtures also exercise decoder classifications normally rejected by
        # opaque SQLite JSON storage. Restore enforcement before resolver reads.
        connection.execute("PRAGMA ignore_check_constraints=ON")
        evaluation_id = complete(connection, source, text=text)
        connection.execute("PRAGMA ignore_check_constraints=OFF")
        result = resolve(connection, source)
        assert_result(result, Reason(reason))
        assert result.outcome is (
            Outcome.UNSUPPORTED_EVIDENCE
            if kind == "UNSUPPORTED"
            else Outcome.NO_APPLICABLE_RESULT
        )
        assert result.selected_evaluation_id == evaluation_id
        assert (
            connection.execute(
                "SELECT response_json FROM evaluations WHERE evaluation_id=?",
                (evaluation_id,),
            ).fetchone()[0]
            == text
        )


def test_f1_change_excludes_before_unsupported_and_malformed_always_raises(connection):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source, input_snapshot_json='{"format":"future"}')
        middle = revise(connection, source)
        changed = revise(connection, middle, invoice_item_name="Phone")
        target = revise(connection, changed)
        opaque(connection, middle)
        assert_result(
            resolve(connection, target), Reason.NO_CONTINUOUS_CANDIDATE, selected=False
        )
        connection.execute(
            "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
            (
                encode_raw_evidence(payload(reimbursement_category="SMARTPHONE")),
                changed.anchor.revision_id,
            ),
        )
        with pytest.raises(MalformedHistoricalJ1History):
            resolve(connection, target)


def test_target_unsupported_cannot_hide_profile_integrity_failure(connection):
    source = seed(connection)
    with write_transaction(connection):
        complete(
            connection,
            source,
            input_snapshot_json=change_definition(source, "instructions"),
        )
        target = revise(connection, source)
        opaque(connection, target)
        with pytest.raises(MalformedHistoricalJ1History):
            resolve(connection, target)


def test_read_only_public_resolution_preserves_pending_work_and_connection_settings(
    connection,
):
    source = seed(connection)
    original = snapshot(connection)
    connection.execute("BEGIN")
    try:
        complete(connection, source)
        target = revise(connection, source)
        before = snapshot(connection)
        changes = connection.total_changes

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        statements = []
        connection.set_trace_callback(statements.append)
        result = resolve(
            connection, target, Settings(openrouter_api_key="must-not-be-used")
        )
        connection.set_trace_callback(None)
        assert_result(result, Reason.RELIABLE_CATEGORY_MATCH, flags=(True, True, True))
        assert connection.row_factory is factory and connection.text_factory is str
        assert connection.in_transaction and connection.total_changes == changes
        assert snapshot(connection) == before
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert "must-not-be-used" not in repr(result)
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")
    assert snapshot(connection) == original


def test_public_resolver_consistent_snapshot_after_concurrent_commit(path, connection):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:
        assert resolve(connection, source).reuse_eligible
        with connect_database(path) as writer, write_transaction(writer):
            target = revise(writer, source, action="CATEGORY_RESPONSE")
        assert resolve(connection, source).reuse_eligible
    finally:
        connection.execute("ROLLBACK")
    connection.execute("BEGIN")
    try:
        assert_result(
            resolve(connection, target), Reason.NO_CONTINUOUS_CANDIDATE, selected=False
        )
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "stage",
    [
        "_read_history",
        "_select_candidate",
        "_compatible_request",
        "interpret_semantic_response",
    ],
)
@pytest.mark.parametrize(
    "exception",
    [
        OverflowError,
        RecursionError,
        MemoryError,
        RuntimeError,
        sqlite3.OperationalError,
    ],
)
def test_unexpected_failures_escape_unchanged_without_writes(
    connection, monkeypatch, stage, exception
):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source)
        failure = exception("injected failure")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(resolver, stage, fail)
        before = snapshot(connection)
        changes = connection.total_changes
        with pytest.raises(exception) as caught:
            resolve(connection, source)
        assert caught.value is failure
        assert snapshot(connection) == before
        assert connection.in_transaction and connection.total_changes == changes


def test_invalid_fixed_definition_is_not_reported_as_persisted_corruption(
    connection, monkeypatch
):
    source = seed(connection)
    with write_transaction(connection):
        complete(connection, source)
        monkeypatch.setattr(semantic_requests, "_MODEL_VERSION", "broken-definition")
        with pytest.raises(semantic_requests.InvalidSemanticDefinition):
            resolve(connection, source)


def test_public_caller_guards_and_target_conflict_precede_history(connection):
    source = seed(connection)
    with pytest.raises(ValueError):
        resolve(connection, source)
    with write_transaction(connection):
        complete(
            connection,
            source,
            input_snapshot_json=change_definition(source, "instructions"),
        )
        with pytest.raises(TargetAnchorConflict):
            resolve_historical_j1(
                connection,
                target=replace(source.anchor, state_version=6),
                settings=Settings(),
            )
        with pytest.raises(LookupError):
            resolve_historical_j1(
                connection,
                target=replace(source.anchor, claim_id="absent"),
                settings=Settings(),
            )
        connection.text_factory = bytes
        with pytest.raises(ValueError):
            resolve(connection, source)
        connection.text_factory = str
        with pytest.raises(TypeError):
            resolve_historical_j1(connection, target=source.anchor, settings={})


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("jev_min_confidence", True, TypeError),
        ("jev_min_confidence", float("nan"), ValueError),
        ("jev_min_probability_margin", 1.1, ValueError),
    ],
)
def test_bypassed_settings_do_not_skip_threshold_validation(
    connection, field, value, error
):
    source = seed(connection)
    settings = Settings.model_construct(**{field: value})
    with write_transaction(connection), pytest.raises(error):
        resolve(connection, source, settings)
