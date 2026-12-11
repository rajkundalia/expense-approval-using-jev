"""Public integration in genuine admission snapshots, without provider work."""

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from uuid import uuid4

import pytest
from test_historical_j1_reader import record
from test_historical_j1_resolver import body, complete
from test_revision_admission_execution import attempt, no_action_seed
from test_revision_context import (
    ACTIONS,
    NOW,
    insert_context_event,
    open_context,
    payload,
    seed,
)
from test_revision_response_admission import seed_counts
from test_semantic_prerequisite_reader import admit, anchor, change_event, snapshot
from test_semantic_prerequisite_retry import failed, failure_context

from expense_approval import semantic_prerequisites as public
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.historical_j1 import (
    J1HistoryOutcome,
    J1HistoryReason,
    MalformedHistoricalJ1History,
    resolve_historical_j1,
)
from expense_approval.initial_admission import admit_initial_claim
from expense_approval.revision_context import RequestReason
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteAnchorConflict,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteMode as Mode,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome as Outcome,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteReason as Reason,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    InvalidSemanticDefinition,
    build_semantic_request,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "integrated-prerequisites.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def assess(connection, claim_id, kind="J1", **changes):
    values = dict(
        target=anchor(connection, claim_id), question_kind=kind, settings=Settings()
    )
    values.update(changes)
    return assess_semantic_prerequisites(connection, **values)


def j1_request(connection, claim_id):
    return build_semantic_request(connection, claim_id=claim_id, question_kind="J1")


def unreachable(*args, **kwargs):
    pytest.fail("An earlier result must not reach this stage")


# The SQL-only J2 transition fixture has no M16 issuer and is not eligible.
# Real J2 transitions and their origin rejection are covered by J2 application
# and final-processing recovery tests; do not fake that authority here.
@pytest.mark.parametrize(
    "kind,retry_state",
    [
        ("J1", None),
        ("J2", None),
        ("J1", "same"),
        ("J2", "same"),
        ("J1", "transition"),
    ],
)
def test_fresh_and_retry_initial_admission_preserve_full_provenance(
    connection, monkeypatch, kind, retry_state
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind=kind
        )
        historical_id = complete(connection, j1_request(connection, admitted.claim_id))
        retry_id = None
        if retry_state is not None:
            retry_id = failed(connection, source)
            if retry_state == "transition":
                failure_context(connection, source, retry_id)
        target = anchor(connection, admitted.claim_id)
        expected_history = (
            resolve_historical_j1(connection, target=target, settings=Settings())
            if kind == "J2"
            else None
        )
        if kind == "J1":
            monkeypatch.setattr(public, "resolve_historical_j1", unreachable)
        before = snapshot(connection)
        result = assess(
            connection, admitted.claim_id, kind, retry_evaluation_id=retry_id
        )
        assert result.outcome is Outcome.ELIGIBLE
        assert result.reason_code is (
            Reason.RETRY_PREREQUISITES_MET
            if retry_id
            else Reason.FRESH_PREREQUISITES_MET
        )
        assert result.mode is (Mode.TECHNICAL_RETRY if retry_id else Mode.FRESH)
        assert result.target_anchor == result.request.anchor == target
        assert result.request == build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind=kind
        )
        assert result.admission.event_id == admitted.event_id
        assert result.admission.original_after_anchor == source.anchor
        assert admitted.event_id in result.examined_admission_event_ids
        assert result.allowance.requested == 1000
        assert (result.context is not None) is (retry_state == "transition")
        if result.context is not None:
            assert result.context.event_id in result.examined_context_event_ids
            assert result.context.context.state.anchor == target
        assert result.retry_evaluation_id == retry_id
        assert (result.retry is not None) is (retry_id is not None)
        if retry_id is not None:
            assert result.retry.source_anchor == source.anchor
            assert result.retry.failure_reason == "TIMEOUT"
        assert result.historical_j1 == expected_history
        if kind == "J2":
            assert result.historical_j1.selected_evaluation_id == historical_id
        assert snapshot(connection) == before and connection.in_transaction


@pytest.mark.parametrize("kind", ["J1", "J2"])
# A synthetic semantic question cannot authorize a fresh response after M16.
# Production clarification/response/finalization tests cover that valid path.
@pytest.mark.parametrize(
    "response_reason",
    [
        reason
        for reason in RequestReason
        if reason is not RequestReason.SEMANTIC_CLARIFICATION
    ],
)
def test_accepted_final_response_is_integrated_without_reconsumption(
    connection, kind, response_reason
):
    from expense_approval.revision_admission import ACTION_COUNTER, RevisionCounters

    maximum = (
        2
        if response_reason
        in (RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION)
        else 1
    )
    counter = ACTION_COUNTER[ACTIONS[response_reason]]
    counts = replace(RevisionCounters(0, 0, 0, 0), **{counter: maximum - 1})
    event, context = seed_counts(connection, response_reason, counts)
    with write_transaction(connection):
        admitted = attempt(connection, event, context, action=ACTIONS[response_reason])
        complete(connection, j1_request(connection, admitted.claim_id))
        before = snapshot(connection)
        result = assess(connection, admitted.claim_id, kind)
        assert result.outcome is Outcome.ELIGIBLE
        assert result.admission.event_id == admitted.event_id
        assert result.admission.original_after_anchor == admitted.after.anchor
        assert result.context.event_id == admitted.event_id
        consumption = result.context.context.consumption
        assert consumption.admission_event_id == admitted.event_id
        assert consumption.obligation == context.obligation
        assert getattr(result.context.context.state.counters, counter) == maximum
        assert result.request.anchor == admitted.after.anchor
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "case,history_outcome,history_reason,reason,outcome",
    [
        (
            "match",
            J1HistoryOutcome.RESOLVED,
            J1HistoryReason.RELIABLE_CATEGORY_MATCH,
            Reason.FRESH_PREREQUISITES_MET,
            Outcome.ELIGIBLE,
        ),
        (
            "unreliable",
            J1HistoryOutcome.RESOLVED,
            J1HistoryReason.UNRELIABLE,
            Reason.J1_PREREQUISITE_NOT_SATISFIED,
            Outcome.INELIGIBLE,
        ),
        (
            "mismatch",
            J1HistoryOutcome.RESOLVED,
            J1HistoryReason.RELIABLE_CATEGORY_MISMATCH,
            Reason.J1_PREREQUISITE_NOT_SATISFIED,
            Outcome.INELIGIBLE,
        ),
        (
            "excluded",
            J1HistoryOutcome.RESOLVED,
            J1HistoryReason.RELIABLE_NON_COVERED,
            Reason.J1_PREREQUISITE_NOT_SATISFIED,
            Outcome.INELIGIBLE,
        ),
        (
            "empty",
            J1HistoryOutcome.NO_APPLICABLE_RESULT,
            J1HistoryReason.NO_CANDIDATE,
            Reason.J1_PREREQUISITE_NOT_SATISFIED,
            Outcome.INELIGIBLE,
        ),
        (
            "pending",
            J1HistoryOutcome.NO_APPLICABLE_RESULT,
            J1HistoryReason.SELECTED_PENDING,
            Reason.J1_PREREQUISITE_NOT_SATISFIED,
            Outcome.INELIGIBLE,
        ),
        (
            "opaque",
            J1HistoryOutcome.UNSUPPORTED_EVIDENCE,
            J1HistoryReason.REQUEST_SNAPSHOT_UNSUPPORTED,
            Reason.J1_PREREQUISITE_UNSUPPORTED,
            Outcome.UNSUPPORTED_EVIDENCE,
        ),
    ],
)
def test_j2_mapping_retains_exact_resolver_object_and_never_falls_back(
    connection, monkeypatch, case, history_outcome, history_reason, reason, outcome
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = j1_request(connection, admitted.claim_id)
        selected = None
        if case in ("pending", "opaque"):
            complete(connection, source)  # An older favorable value is no fallback.
            selected = record(
                connection,
                source,
                started_at=(NOW + timedelta(seconds=3)).isoformat(),
                input_snapshot_json='{"format":"future"}'
                if case == "opaque"
                else source.input_snapshot_json,
            )
        elif case != "empty":
            selected = complete(
                connection,
                source,
                text=json.dumps(
                    body(
                        source,
                        label="SMARTPHONE"
                        if case == "mismatch"
                        else "OTHER"
                        if case == "excluded"
                        else "WELLNESS",
                        confidence=0.69 if case == "unreliable" else 0.7,
                    )
                ),
            )
        expected = resolve_historical_j1(
            connection, target=source.anchor, settings=Settings()
        )
        calls = []

        def resolve(connected, *, target, settings):
            calls.append((connected, target, settings))
            actual = resolve_historical_j1(connected, target=target, settings=settings)
            assert actual == expected
            return expected

        monkeypatch.setattr(public, "resolve_historical_j1", resolve)
        effective = Settings()
        before = snapshot(connection)
        result = assess(connection, admitted.claim_id, "J2", settings=effective)
        assert calls == [(connection, source.anchor, effective)]
        assert calls[0][2] is effective
        assert result.historical_j1 is expected
        assert (
            expected.outcome is history_outcome
            and expected.reason_code is history_reason
        )
        assert expected.selected_evaluation_id == selected
        assert result.reason_code is reason and result.outcome is outcome
        assert (result.request is not None) is (outcome is Outcome.ELIGIBLE)
        assert result.allowance is not None and result.admission is not None
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "confidence,margin,eligible",
    [
        (0.7, 0.3, True),
        (0.7000000000000001, 0.3, False),
        (0.7, 0.30000000000000004, False),
        (0.6, 0.2, True),
    ],
)
def test_effective_thresholds_are_shared_exactly_with_history(
    connection, confidence, margin, eligible
):
    admitted = admit(connection)
    with write_transaction(connection):
        complete(connection, j1_request(connection, admitted.claim_id))
        settings = Settings(
            jev_min_confidence=confidence, jev_min_probability_margin=margin
        )
        result = assess(connection, admitted.claim_id, "J2", settings=settings)
        assert (result.outcome is Outcome.ELIGIBLE) is eligible
        assert (
            result.min_confidence
            == result.historical_j1.min_confidence
            == Fraction(str(confidence))
        )
        assert (
            result.min_probability_margin
            == result.historical_j1.min_probability_margin
            == Fraction(str(margin))
        )


@pytest.mark.parametrize("add_post_response_j1", [False, True])
def test_j2_cannot_reuse_j1_from_before_accepted_counted_response(
    connection, add_post_response_j1
):
    event, context = seed(connection)
    with write_transaction(connection):
        prior = complete(
            connection, j1_request(connection, context.state.anchor.claim_id)
        )
        admitted = attempt(
            connection, event, context, action=ACTIONS[RequestReason.J1_UNRELIABLE]
        )
        selected = (
            complete(connection, j1_request(connection, admitted.claim_id))
            if add_post_response_j1
            else None
        )
        before = snapshot(connection)
        result = assess(connection, admitted.claim_id, "J2")
        assert result.reason_code is (
            Reason.FRESH_PREREQUISITES_MET
            if add_post_response_j1
            else Reason.J1_PREREQUISITE_NOT_SATISFIED
        )
        assert result.historical_j1.selected_evaluation_id == selected
        assert result.historical_j1.selected_evaluation_id != prior
        assert (
            result.context.context.consumption.admission_event_id == admitted.event_id
        )
        assert snapshot(connection) == before


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_ordinary_admission_returns_current_request_and_preserves_reused_j1_source(
    connection, kind
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        source = j1_request(connection, context.state.anchor.claim_id)
        selected = complete(connection, source)
        admitted = attempt(
            connection,
            event,
            context,
            raw_input=payload(employee_justification="For daily running"),
        )
        before = snapshot(connection)
        result = assess(connection, admitted.claim_id, kind)
        assert result.outcome is Outcome.ELIGIBLE
        assert result.admission.event_id == result.context.event_id == admitted.event_id
        assert result.request.anchor == admitted.after.anchor
        assert result.context.context.consumption is None
        if kind == "J2":
            assert (
                dict(result.request.state)["employee_justification"]
                == "For daily running"
            )
            assert result.historical_j1.selected_evaluation_id == selected
            assert result.historical_j1.source_anchor == source.anchor
            assert len(result.historical_j1.evidence_interval) == 2
        assert snapshot(connection) == before


@pytest.mark.parametrize("blocker", ["pending", "stale", "diagnostic"])
def test_conclusive_retry_blocker_precedes_unsupported_admission_without_proven_r(
    connection, monkeypatch, blocker
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = j1_request(connection, admitted.claim_id)
        changes = dict(input_snapshot_json='{"format":"future"}')
        if blocker == "pending":
            changes.update(completed_at=None, error_json=None)
        else:
            changes.update(write_disposition=blocker.upper())
        retry_id = failed(connection, source, **changes)
        change_event(connection, admitted.event_id, lambda doc: doc.update(version=99))
        monkeypatch.setattr(public, "build_semantic_request", unreachable)
        monkeypatch.setattr(public, "resolve_historical_j1", unreachable)
        before = snapshot(connection)
        result = assess(connection, admitted.claim_id, retry_evaluation_id=retry_id)
        assert result.outcome is Outcome.INELIGIBLE
        assert (
            result.reason_code
            is {
                "pending": Reason.RETRY_NOT_TECHNICAL_FAILURE,
                "stale": Reason.RETRY_STALE,
                "diagnostic": Reason.RETRY_ROLE_INELIGIBLE,
            }[blocker]
        )
        assert result.retry_evaluation_id == retry_id
        assert (
            result.retry
            is result.admission
            is result.allowance
            is result.historical_j1
            is result.request
            is None
        )
        assert result.examined_admission_event_ids == (admitted.event_id,)
        assert snapshot(connection) == before


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize(
    "blocker",
    ["terminal", "open", "no-action", "admission", "allowance", "identity", "retry"],
)
def test_early_returns_skip_current_request_and_j1_history_and_retain_reached_facts(
    connection, monkeypatch, kind, blocker
):
    if blocker in ("open", "no-action"):
        event, context = (
            seed(connection) if blocker == "open" else no_action_seed(connection)
        )
        claim_id = context.state.anchor.claim_id
    elif blocker == "admission":
        with write_transaction(connection):
            claim_id = insert_initial_claim(
                connection, raw_input=payload(), submitted_at=NOW
            )
    else:
        claim_id = admit(connection).claim_id
    with write_transaction(connection):
        changes = {}
        if blocker == "terminal":
            changes["retry_evaluation_id"] = "missing"
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                (claim_id,),
            )
        elif blocker in ("allowance", "identity"):
            other = insert_initial_claim(
                connection,
                raw_input=payload(
                    invoice_number="other",
                    invoice_item_amount="30000",
                    requested_reimbursement="30000",
                ),
                submitted_at=NOW,
            )
            if blocker == "allowance":
                connection.execute(
                    "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
                    (other,),
                )
            else:
                connection.execute("DROP INDEX claims_blocking_identity")
                connection.execute(
                    "UPDATE claims SET normalized_invoice_number='invoice' WHERE claim_id=?",
                    (other,),
                )
        elif blocker == "retry":
            changes["retry_evaluation_id"] = "missing"
        monkeypatch.setattr(public, "build_semantic_request", unreachable)
        monkeypatch.setattr(public, "resolve_historical_j1", unreachable)
        before = snapshot(connection)
        result = assess(connection, claim_id, kind, **changes)
        assert (
            result.reason_code
            is {
                "terminal": Reason.CURRENT_STATE_INELIGIBLE,
                "open": Reason.EMPLOYEE_RESPONSE_REQUIRED,
                "no-action": Reason.NO_EVALUATION_OBLIGATION,
                "admission": Reason.ADMISSION_UNPROVEN,
                "allowance": Reason.ALLOWANCE_EXCEEDED,
                "identity": Reason.IDENTITY_BLOCKED,
                "retry": Reason.RETRY_WITNESS_NOT_FOUND,
            }[blocker]
        )
        assert result.request is result.historical_j1 is None
        assert (result.allowance is not None) is (blocker == "allowance")
        if blocker == "identity":
            assert result.blocking_claim_id == other
        if blocker in ("open", "no-action"):
            assert result.context.event_id == event
            assert (
                result.admission is None
            )  # Conclusive context precedes missing admission.
        if blocker == "retry":
            assert result.retry_evaluation_id == "missing" and result.retry is None
        assert snapshot(connection) == before


@pytest.mark.parametrize("opaque", ["admission", "evidence", "context", "retry"])
def test_unsupported_precedence_retention_and_no_fabricated_references(
    connection, monkeypatch, opaque
):
    class Item(str):
        pass

    admitted = admit(
        connection,
        **(
            {"invoice_item_name": Item("Running shoes")} if opaque == "evidence" else {}
        ),
    )
    with write_transaction(connection):
        source = (
            build_semantic_request(
                connection, claim_id=admitted.claim_id, question_kind="J2"
            )
            if opaque != "evidence"
            else None
        )
        retry_id = (
            failed(connection, source, input_snapshot_json='{"format":"future"}')
            if source
            else None
        )
        if opaque == "admission":
            change_event(
                connection, admitted.event_id, lambda doc: doc.update(version=99)
            )
        if opaque in ("admission", "evidence", "context"):
            context = open_context(
                claim=admitted.claim_id, revision=admitted.revision_id, event="opaque"
            )
            insert_context_event(
                connection,
                "opaque",
                context,
                mutate=lambda doc: doc["context_after"].update(version=99),
            )
            connection.execute(
                "UPDATE claims SET status='NEED_INFO',reason_code='FIELD_CORRECTION',state_version=2 WHERE claim_id=?",
                (admitted.claim_id,),
            )
        monkeypatch.setattr(public, "build_semantic_request", unreachable)
        monkeypatch.setattr(public, "resolve_historical_j1", unreachable)
        result = assess(
            connection, admitted.claim_id, "J2", retry_evaluation_id=retry_id
        )
        assert result.outcome is Outcome.UNSUPPORTED_EVIDENCE
        assert (
            result.reason_code
            is {
                "admission": Reason.ADMISSION_FORMAT_UNSUPPORTED,
                "evidence": Reason.CURRENT_EVIDENCE_UNSUPPORTED,
                "context": Reason.CONTEXT_FORMAT_UNSUPPORTED,
                "retry": Reason.RETRY_SNAPSHOT_UNSUPPORTED,
            }[opaque]
        )
        assert (
            result.request
            is result.historical_j1
            is result.allowance
            is result.retry
            is None
        )
        assert (result.admission is None) is (opaque == "admission")
        assert result.context is None
        assert result.retry_evaluation_id == retry_id
        assert admitted.event_id in result.examined_admission_event_ids
        if opaque != "retry":
            assert result.examined_context_event_ids == ("opaque",)


def test_required_integrity_precedes_terminal_blocker_and_later_history_is_unreached(
    connection, monkeypatch
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind="J2"
        )
        envelope = json.loads(source.input_snapshot_json)
        envelope["anchor"]["revision_id"] = "contradictory"
        retry_id = failed(connection, source, input_snapshot_json=json.dumps(envelope))
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (admitted.claim_id,),
        )
        monkeypatch.setattr(public, "build_semantic_request", unreachable)
        monkeypatch.setattr(public, "resolve_historical_j1", unreachable)
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            assess(connection, admitted.claim_id, "J2", retry_evaluation_id=retry_id)
        # Unnamed evaluation history is not part of this terminal preflight.
        assert (
            assess(connection, admitted.claim_id, "J2").reason_code
            is Reason.CURRENT_STATE_INELIGIBLE
        )
        assert snapshot(connection) == before


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_historical_integrity_is_reached_only_for_j2(connection, kind):
    admitted = admit(connection)
    with write_transaction(connection):
        source = j1_request(connection, admitted.claim_id)
        envelope = json.loads(source.input_snapshot_json)
        envelope["request"]["questions"][source.question_name]["instructions"] += (
            " altered"
        )
        complete(connection, source, input_snapshot_json=json.dumps(envelope))
        if kind == "J2":
            with pytest.raises(MalformedHistoricalJ1History):
                assess(connection, admitted.claim_id, kind)
        else:
            assert (
                assess(connection, admitted.claim_id, kind).outcome is Outcome.ELIGIBLE
            )


@pytest.mark.parametrize(
    "stage,error_type",
    [
        ("build_semantic_request", ValueError),
        ("build_semantic_request", TypeError),
        ("build_semantic_request", InvalidSemanticDefinition),
        ("resolve_historical_j1", MalformedHistoricalJ1History),
        ("resolve_historical_j1", RuntimeError),
        ("resolve_historical_j1", OverflowError),
        ("resolve_historical_j1", RecursionError),
        ("resolve_historical_j1", MemoryError),
        ("resolve_historical_j1", sqlite3.OperationalError),
    ],
)
def test_later_stage_exceptions_preserve_identity_and_pending_work(
    connection, monkeypatch, stage, error_type
):
    admitted = admit(connection)
    failure = error_type("injected")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        complete(connection, j1_request(connection, admitted.claim_id))
        before = snapshot(connection)
        monkeypatch.setattr(public, stage, fail)
        with pytest.raises(error_type) as caught:
            assess(connection, admitted.claim_id, "J2")
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == before


@pytest.mark.parametrize(
    "case,error_type",
    [
        ("kind", ValueError),
        ("settings", TypeError),
        ("confidence", ValueError),
        ("margin", ValueError),
        ("retry", ValueError),
        ("target", TypeError),
        ("connection", TypeError),
        ("text", ValueError),
    ],
)
def test_caller_validation_precedes_missing_claim(connection, case, error_type):
    values = dict(
        target=EvidenceAnchor("missing", "revision", 1, None, 1),
        question_kind="J1",
        settings=Settings(),
    )
    connected = connection
    if case == "kind":
        values["question_kind"] = "J3"
    elif case == "settings":
        values["settings"] = object()
    elif case in ("confidence", "margin"):
        values["settings"] = Settings.model_construct(
            **{
                "jev_min_confidence"
                if case == "confidence"
                else "jev_min_probability_margin": 2.0
            }
        )
    elif case == "retry":
        values["retry_evaluation_id"] = ""
    elif case == "target":
        values["target"] = object()
    elif case == "connection":
        connected = object()
    else:
        connection.text_factory = bytes
    connection.execute("BEGIN")
    try:
        with pytest.raises(error_type):
            assess_semantic_prerequisites(connected, **values)
        assert connection.in_transaction
    finally:
        connection.text_factory = str
        connection.execute("ROLLBACK")


def test_missing_claim_stale_anchor_and_explicit_transaction(connection):
    admitted = admit(connection)
    target = anchor(connection, admitted.claim_id)
    with pytest.raises(ValueError):
        assess_semantic_prerequisites(
            connection, target=target, question_kind="J1", settings=Settings()
        )
    with write_transaction(connection):
        with pytest.raises(LookupError):
            assess_semantic_prerequisites(
                connection,
                target=replace(target, claim_id="missing"),
                question_kind="J1",
                settings=Settings(),
            )
        with pytest.raises(PrerequisiteAnchorConflict):
            assess_semantic_prerequisites(
                connection,
                target=replace(target, state_version=2),
                question_kind="J1",
                settings=Settings(),
            )


def test_pending_admission_is_visible_and_public_assessment_preserves_read_only_transaction(
    connection,
):
    original = snapshot(connection)
    connection.execute("BEGIN")
    try:
        admitted = admit_initial_claim(
            connection, operation_id=str(uuid4()), raw_input=payload(), submitted_at=NOW
        )
        complete(connection, j1_request(connection, admitted.claim_id))
        pending = snapshot(connection)
        changes = connection.total_changes

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        statements = []
        connection.set_trace_callback(statements.append)
        result = assess(connection, admitted.claim_id, "J2")
        connection.set_trace_callback(None)
        assert result.outcome is Outcome.ELIGIBLE
        assert connection.in_transaction and connection.total_changes == changes
        assert connection.row_factory is factory and connection.text_factory is str
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert snapshot(connection) == pending
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")
    assert snapshot(connection) == original


@pytest.mark.parametrize("mutation", ["allowance", "history"])
def test_local_checks_request_and_history_share_one_wal_snapshot(
    connection, path, monkeypatch, mutation
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = j1_request(connection, admitted.claim_id)
        selected = complete(connection, source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:

        def build(connected, **kwargs):
            assert connected is connection and connected.in_transaction
            with connect_database(path) as writer, write_transaction(writer):
                if mutation == "allowance":
                    other = insert_initial_claim(
                        writer,
                        raw_input=payload(
                            invoice_number="concurrent",
                            invoice_item_amount="30000",
                            requested_reimbursement="30000",
                        ),
                        submitted_at=NOW,
                    )
                    writer.execute(
                        "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
                        (other,),
                    )
                else:
                    record(
                        writer,
                        source,
                        started_at=(NOW + timedelta(seconds=3)).isoformat(),
                    )
            return build_semantic_request(connected, **kwargs)

        monkeypatch.setattr(public, "build_semantic_request", build)
        result = assess(connection, admitted.claim_id, "J2")
        assert result.outcome is Outcome.ELIGIBLE
        assert result.historical_j1.selected_evaluation_id == selected
        assert result.request.anchor == source.anchor
        assert result.allowance.consumed == 0 and connection.in_transaction
    finally:
        connection.execute("ROLLBACK")
    monkeypatch.setattr(public, "build_semantic_request", build_semantic_request)
    with write_transaction(connection):
        result = assess(connection, admitted.claim_id, "J2")
        assert result.reason_code is (
            Reason.ALLOWANCE_EXCEEDED
            if mutation == "allowance"
            else Reason.J1_PREREQUISITE_NOT_SATISFIED
        )
