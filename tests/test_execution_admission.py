"""Execution admission authority, replay and transaction integration only."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone
from fractions import Fraction
from threading import Event
from uuid import uuid4

import pytest
from test_execution_provenance import (
    admission_fixture,
    capture_fixture,
    corruption,
    mutate_document,
)
from test_historical_j1_reader import record
from test_historical_j1_resolver import complete
from test_revision_context import ACTIONS, NOW, payload, seed
from test_revision_response_admission import seed_counts
from test_semantic_prerequisite_reader import admit, anchor, snapshot
from test_semantic_prerequisite_retry import failed, response

import expense_approval._semantic_execution_admission as implementation
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    UnsupportedDatabaseSchema,
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import complete_evaluation, get_evaluation
from expense_approval.revision_admission import ACTION_COUNTER, RevisionCounters
from expense_approval.revision_context import RequestReason
from expense_approval.semantic_execution import (
    ExecutionAdmissionBlocker as Blocker,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionConflict,
    ExecutionCompletionRequired,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
    admit_semantic_execution,
    read_execution_provenance,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome as Outcome,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteAnchorConflict,
    PrerequisiteOutcome,
    PrerequisiteReason,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_requests import build_semantic_request
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "admission.sqlite3"
    initialize_database(database)
    return database


@pytest.fixture
def connection(path):
    with connect_database(path) as c:
        yield c


def command(c, claim_id, **changes):
    values = dict(
        evaluation_id="execution",
        evaluation_run_id="run",
        target=anchor(c, claim_id),
        question_kind="J1",
        settings=Settings(),
        admitted_at=NOW + timedelta(seconds=20),
    )
    values.update(changes)
    return values


def execute(c, claim_id, **changes):
    return admit_semantic_execution(c, **command(c, claim_id, **changes))


def unchanged_claims(c):
    return snapshot(c)[:3]


def counts(c):
    return tuple(
        c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in (
            "evaluations",
            "semantic_execution_admissions",
            "semantic_execution_captures",
        )
    )


def unreachable(*args, **kwargs):
    pytest.fail("Historical replay/earlier blocker reached fresh work")


def test_real_admission_binds_exact_assessed_request_settings_and_projections(
    connection, monkeypatch
):
    initial = admit(connection)
    settings = Settings(
        jev_min_confidence=0.81,
        jev_min_probability_margin=0.22,
        openrouter_api_key="secret-must-not-persist",
    )
    with write_transaction(connection):
        before = unchanged_claims(connection)
        expected = assess_semantic_prerequisites(
            connection,
            target=anchor(connection, initial.claim_id),
            question_kind="J1",
            settings=settings,
        )
        observed = []
        real = implementation.assess_semantic_prerequisites

        def assess(c, **kwargs):
            assert c is connection and c.in_transaction
            value = real(c, **kwargs)
            observed.append(value)
            return value

        monkeypatch.setattr(implementation, "assess_semantic_prerequisites", assess)
        result = execute(connection, initial.claim_id, settings=settings)
        assert result.outcome is Outcome.ADMITTED and not result.replayed
        assert result.assessment is observed[0] and result.assessment == expected
        assert result.admission.assessment is result.assessment
        assert result.assessment.min_confidence == Fraction(81, 100)
        assert result.admission.evidence.identity[-1] == "1"
        stored = get_evaluation(connection, "execution")
        assert stored["input_snapshot_json"] == expected.request.input_snapshot_json
        assert stored["started_at"] == result.admission.admitted_at.isoformat(
            timespec="microseconds"
        )
        assert stored["completed_at"] is None and counts(connection) == (1, 1, 0)
        assert (
            read_execution_provenance(connection, evaluation_id="execution").admission
            == result.admission
        )
        document = connection.execute(
            "SELECT admission_json FROM semantic_execution_admissions"
        ).fetchone()[0]
        assert "secret-must-not-persist" not in document and "api_key" not in document
        assert unchanged_claims(connection) == before and connection.in_transaction
        with pytest.raises(FrozenInstanceError):
            result.replayed = True
        with pytest.raises(ExecutionCompletionRequired):
            complete_evaluation(
                connection,
                evaluation_id="execution",
                claim_id=initial.claim_id,
                completed_at=NOW + timedelta(seconds=30),
                response_json=None,
                failure_code="TIMEOUT",
            )


# SQL-only semantic questions lack the required M16 issuer provenance.
# Valid semantic response admission/capture is covered through real J2 producers.
@pytest.mark.parametrize(
    "reason",
    [
        reason
        for reason in RequestReason
        if reason is not RequestReason.SEMANTIC_CLARIFICATION
    ],
)
def test_counted_final_response_retains_context_and_does_not_reconsume(
    connection, reason
):
    maximum = (
        2
        if reason
        in (RequestReason.J1_CATEGORY_MISMATCH, RequestReason.SEMANTIC_CLARIFICATION)
        else 1
    )
    counters = replace(
        RevisionCounters(0, 0, 0, 0), **{ACTION_COUNTER[ACTIONS[reason]]: maximum - 1}
    )
    event, context = seed_counts(connection, reason, counters)
    from test_revision_admission_execution import attempt

    with write_transaction(connection):
        admitted = attempt(connection, event, context, action=ACTIONS[reason])
        before = unchanged_claims(connection)
        result = execute(connection, admitted.claim_id)
        assert result.outcome is Outcome.ADMITTED
        assert (
            result.assessment.context.context.consumption.admission_event_id
            == admitted.event_id
        )
        assert unchanged_claims(connection) == before
        assert (
            read_execution_provenance(connection, evaluation_id="execution").admission
            == result.admission
        )


@pytest.mark.parametrize(
    "case",
    [
        "terminal",
        "open",
        "legacy",
        "retry-missing",
        "allowance",
        "identity",
        "j2-history",
    ],
)
def test_blocked_admission_is_nonpersistent_and_retains_exact_assessment(
    connection, monkeypatch, case
):
    if case == "open":
        _, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
        claim_id = context.state.anchor.claim_id
    elif case == "legacy":
        with write_transaction(connection):
            claim_id = insert_initial_claim(
                connection, raw_input=payload(), submitted_at=NOW
            )
    else:
        claim_id = admit(connection).claim_id
    with write_transaction(connection):
        if case == "terminal":
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                (claim_id,),
            )
        if case in ("allowance", "identity"):
            other = insert_initial_claim(
                connection,
                raw_input=payload(
                    invoice_number="other",
                    invoice_item_amount="30000",
                    requested_reimbursement="30000",
                ),
                submitted_at=NOW,
            )
            connection.execute(
                "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
                (other,),
            )
            if case == "identity":
                # The supported unique index prevents constructing a duplicate
                # active key. Inject only the lookup observation to exercise
                # M13's blocker and retention through the admission boundary.
                monkeypatch.setattr(
                    "expense_approval._semantic_prerequisite_eligibility._blocking_owner",
                    lambda *args, **kwargs: other,
                )
        values = command(
            connection,
            claim_id,
            question_kind="J2" if case == "j2-history" else "J1",
            retry_evaluation_id="missing" if case == "retry-missing" else None,
        )
        expected = assess_semantic_prerequisites(
            connection,
            **{
                k: v
                for k, v in values.items()
                if k in ("target", "question_kind", "settings", "retry_evaluation_id")
            },
        )
        assert expected.outcome is not PrerequisiteOutcome.ELIGIBLE
        assert (
            expected.reason_code
            is {
                "terminal": PrerequisiteReason.CURRENT_STATE_INELIGIBLE,
                "open": PrerequisiteReason.EMPLOYEE_RESPONSE_REQUIRED,
                "legacy": PrerequisiteReason.ADMISSION_UNPROVEN,
                "retry-missing": PrerequisiteReason.RETRY_WITNESS_NOT_FOUND,
                "allowance": PrerequisiteReason.ALLOWANCE_EXCEEDED,
                "identity": PrerequisiteReason.IDENTITY_BLOCKED,
                "j2-history": PrerequisiteReason.J1_PREREQUISITE_NOT_SATISFIED,
            }[case]
        )
        before = snapshot(connection), counts(connection)
        monkeypatch.setattr(implementation, "read_execution_provenance", unreachable)
        result = admit_semantic_execution(connection, **values)
        assert result.outcome is Outcome.BLOCKED and result.assessment == expected
        assert result.blocker is Blocker.PREREQUISITES_NOT_MET
        assert result.admission is None and not result.replayed
        assert (snapshot(connection), counts(connection)) == before


def test_allowance_renewed_without_anchor_change_and_blocked_id_not_reserved(
    connection,
):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)
        first = admit_semantic_execution(connection, **values)
        other = insert_initial_claim(
            connection,
            raw_input=payload(
                invoice_number="other",
                invoice_item_amount="30000",
                requested_reimbursement="30000",
            ),
            submitted_at=NOW,
        )
        connection.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (other,),
        )
        blocked_values = dict(values, evaluation_id="blocked")
        denied = admit_semantic_execution(connection, **blocked_values)
        assert denied.assessment.reason_code is PrerequisiteReason.ALLOWANCE_EXCEEDED
        assert denied.assessment.target_anchor == first.assessment.target_anchor
        assert get_evaluation(connection, "blocked") is None
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=3 WHERE claim_id=?",
            (other,),
        )
        allowed = admit_semantic_execution(connection, **blocked_values)
        assert allowed.outcome is Outcome.ADMITTED and not allowed.replayed
        assert counts(connection) == (2, 2, 0)


@pytest.mark.parametrize(
    "later", ["cancel", "revision", "allowance", "history", "capture"]
)
def test_durable_replay_precedes_current_checks(connection, path, monkeypatch, later):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)
        original = admit_semantic_execution(connection, **values)
    with write_transaction(connection):
        if later == "cancel":
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                (initial.claim_id,),
            )
        elif later == "revision":
            from expense_approval.claim_changes import correct_claim

            connection.execute(
                "UPDATE claims SET status='NEED_INFO',state_version=2 WHERE claim_id=?",
                (initial.claim_id,),
            )
            changed = correct_claim(
                connection,
                claim_id=initial.claim_id,
                operation_id=str(uuid4()),
                action_kind="ORDINARY_CORRECTION",
                expected_status="NEED_INFO",
                expected_evidence_version=1,
                expected_state_version=2,
                occurred_at=NOW + timedelta(seconds=40),
                raw_input=payload(employee_justification="Changed"),
            )
            assert changed.outcome == "ACCEPTED"
        elif later == "allowance":
            other = insert_initial_claim(
                connection,
                raw_input=payload(
                    invoice_number="other",
                    invoice_item_amount="30000",
                    requested_reimbursement="30000",
                ),
                submitted_at=NOW,
            )
            connection.execute(
                "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
                (other,),
            )
        elif later == "history":
            source = build_semantic_request(
                connection, claim_id=initial.claim_id, question_kind="J1"
            )
            complete(connection, source)
        else:
            capture_fixture(connection, original.admission)
    monkeypatch.setattr(implementation, "assess_semantic_prerequisites", unreachable)
    with connect_database(path) as reopened, write_transaction(reopened):
        before = snapshot(reopened), counts(reopened)
        result = admit_semantic_execution(
            reopened,
            **dict(
                values,
                settings=Settings(openrouter_api_key="new-credential"),
                admitted_at=values["admitted_at"].astimezone(
                    timezone(timedelta(hours=5, minutes=30))
                ),
            ),
        )
        assert result.replayed and result.admission == original.admission
        assert (snapshot(reopened), counts(reopened)) == before


@pytest.mark.parametrize(
    "change", ["run", "target", "kind", "time", "confidence", "margin", "retry"]
)
def test_conflicting_reuse(connection, change):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)
        admit_semantic_execution(connection, **values)
        altered = dict(values)
        if change == "run":
            altered["evaluation_run_id"] = "other"
        elif change == "target":
            altered["target"] = replace(values["target"], state_version=2)
        elif change == "kind":
            altered["question_kind"] = "J2"
        elif change == "time":
            altered["admitted_at"] += timedelta(microseconds=1)
        elif change == "confidence":
            altered["settings"] = Settings(jev_min_confidence=0.8)
        elif change == "margin":
            altered["settings"] = Settings(jev_min_probability_margin=0.2)
        else:
            altered["retry_evaluation_id"] = "other"
        before = snapshot(connection), counts(connection)
        with pytest.raises(ExecutionAdmissionConflict):
            admit_semantic_execution(connection, **altered)
        assert (snapshot(connection), counts(connection)) == before


@pytest.mark.parametrize("completed", [False, True])
def test_legacy_evaluation_cannot_be_promoted(connection, completed):
    initial = admit(connection)
    with write_transaction(connection):
        source = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        identifier = (
            failed(connection, source) if completed else record(connection, source)
        )
        before = snapshot(connection), counts(connection)
        with pytest.raises(ExecutionAdmissionConflict):
            execute(connection, initial.claim_id, evaluation_id=identifier)
        assert (snapshot(connection), counts(connection)) == before


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_witness_chronology_and_supported_j2_gate(connection, retry, offset):
    initial = admit(connection)
    with write_transaction(connection):
        if retry:
            material = build_semantic_request(
                connection, claim_id=initial.claim_id, question_kind="J1"
            )
            identifier = failed(connection, material)
            completed = NOW + timedelta(seconds=1)
        else:
            source = admission_fixture(connection, initial.claim_id)
            capture = capture_fixture(connection, source)
            identifier, completed = source.evaluation_id, capture.completed_at
        before = counts(connection), unchanged_claims(connection)
        values = dict(
            question_kind="J1" if retry else "J2",
            retry_evaluation_id=identifier if retry else None,
            admitted_at=completed + timedelta(microseconds=offset),
        )
        if offset < 0:
            with pytest.raises(ValueError, match="precedes"):
                execute(connection, initial.claim_id, **values)
            assert (counts(connection), unchanged_claims(connection)) == before
        else:
            result = execute(connection, initial.claim_id, **values)
            assert result.outcome is Outcome.ADMITTED
            assert result.admission.selected_j1_evaluation_id == (
                None if retry else identifier
            )
            assert result.assessment.retry_evaluation_id == (
                identifier if retry else None
            )
            assert (
                read_execution_provenance(
                    connection, evaluation_id="execution"
                ).admission
                == result.admission
            )


@pytest.mark.parametrize(
    "state",
    [
        "legacy",
        "unattested",
        "opaque-admission",
        "opaque-capture",
        "opaque-interpretation",
        "malformed",
    ],
)
def test_selected_j1_gate_and_no_favorable_fallback(connection, state):
    initial = admit(connection)
    with write_transaction(connection):
        earlier = admission_fixture(
            connection, initial.claim_id, at=NOW + timedelta(seconds=2)
        )
        capture_fixture(connection, earlier)
        if state == "legacy":
            request = build_semantic_request(
                connection, claim_id=initial.claim_id, question_kind="J1"
            )
            identifier = record(
                connection,
                request,
                started_at=(NOW + timedelta(seconds=10)).isoformat(),
                completed_at=(NOW + timedelta(seconds=11)).isoformat(),
                response_json=response(request),
            )
        else:
            selected = admission_fixture(connection, initial.claim_id)
            captured = capture_fixture(
                connection,
                selected,
                revision="future"
                if state == "opaque-interpretation"
                else "j1-j2-choice-v1",
            )
            identifier = selected.evaluation_id
            if state == "unattested":
                with corruption(connection):
                    connection.execute(
                        "DELETE FROM semantic_execution_captures WHERE evaluation_id=?",
                        (identifier,),
                    )
            elif state.startswith("opaque-") and state != "opaque-interpretation":
                table = (
                    "semantic_execution_admissions"
                    if state == "opaque-admission"
                    else "semantic_execution_captures"
                )
                mutate_document(
                    connection,
                    table,
                    identifier,
                    lambda value: value.update(version=99),
                )
            elif state == "malformed":
                with corruption(connection):
                    connection.execute(
                        "UPDATE evaluations SET started_at=? WHERE evaluation_id=?",
                        (
                            (selected.admitted_at - timedelta(seconds=1)).isoformat(),
                            identifier,
                        ),
                    )
            assert captured.response_json is not None
        before = snapshot(connection), counts(connection)
        if state == "malformed":
            with pytest.raises(MalformedExecutionProvenance):
                execute(connection, initial.claim_id, question_kind="J2")
        else:
            result = execute(connection, initial.claim_id, question_kind="J2")
            assert result.outcome is Outcome.BLOCKED
            assert result.assessment.outcome is PrerequisiteOutcome.ELIGIBLE
            assert result.assessment.historical_j1.selected_evaluation_id == identifier
            assert result.blocker is (
                Blocker.J1_EXECUTION_PROVENANCE_UNSUPPORTED
                if state.startswith("opaque-")
                else Blocker.J1_EXECUTION_PROVENANCE_UNPROVEN
            )
        assert (snapshot(connection), counts(connection)) == before


def test_j1_original_thresholds_are_preserved_separately_from_j2_reassessment(
    connection,
):
    initial = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(
            connection, initial.claim_id, settings=Settings(jev_min_confidence=0.9)
        )
        original_capture = capture_fixture(connection, source)
        result = execute(connection, initial.claim_id, question_kind="J2")
        assert result.outcome is Outcome.ADMITTED
        assert result.assessment.historical_j1.interpreted_result.reliability.reliable
        reread = read_execution_provenance(
            connection, evaluation_id=source.evaluation_id
        )
        assert reread.capture == original_capture
        assert reread.admission.assessment.min_confidence == Fraction(9, 10)


@pytest.mark.parametrize("corrupt", [False, True])
def test_replay_fails_closed_for_unsupported_or_malformed_history(connection, corrupt):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)
        admit_semantic_execution(connection, **values)
        mutate_document(
            connection,
            "semantic_execution_admissions",
            "execution",
            lambda value: value.update(version=99),
        )
        if corrupt:
            with corruption(connection):
                connection.execute(
                    "UPDATE evaluations SET started_at=? WHERE evaluation_id='execution'",
                    (NOW.isoformat(),),
                )
        before = snapshot(connection), counts(connection)
        with pytest.raises(
            MalformedExecutionProvenance if corrupt else UnsupportedExecutionProvenance
        ):
            admit_semantic_execution(connection, **values)
        assert (snapshot(connection), counts(connection)) == before


def test_chronology_precedes_opaque_selected_capture(connection):
    initial = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, initial.claim_id)
        capture = capture_fixture(connection, source, revision="future")
        with pytest.raises(ValueError, match="precedes"):
            execute(
                connection,
                initial.claim_id,
                question_kind="J2",
                admitted_at=capture.completed_at - timedelta(microseconds=1),
            )


@pytest.mark.parametrize(
    "stage", ["evaluation", "admission", "ignore", "abort-transaction"]
)
def test_savepoint_rollback_preserves_prior_caller_work_and_error_identity(
    connection, monkeypatch, stage
):
    initial = admit(connection)
    with write_transaction(connection):
        # Prepare schema-valid TEMP triggers: main schema is unchanged.
        if stage != "evaluation":
            action = (
                "RAISE(IGNORE)"
                if stage == "ignore"
                else "RAISE(ROLLBACK, 'injected')"
                if stage == "abort-transaction"
                else "RAISE(ABORT, 'injected')"
            )
            connection.execute(
                f"CREATE TEMP TRIGGER injected BEFORE INSERT ON main.semantic_execution_admissions BEGIN SELECT {action}; END"
            )
    connection.execute("BEGIN IMMEDIATE")
    try:
        insert_initial_claim(
            connection, raw_input=payload(invoice_number="prior-work"), submitted_at=NOW
        )
        prior = snapshot(connection)
        sentinel = RuntimeError("original insertion error")
        if stage == "evaluation":
            real = implementation.create_evaluation

            def broken(*args, **kwargs):
                real(*args, **kwargs)
                raise sentinel

            monkeypatch.setattr(implementation, "create_evaluation", broken)
        with pytest.raises((RuntimeError, sqlite3.IntegrityError)) as caught:
            execute(connection, initial.claim_id)
        if stage == "evaluation":
            assert caught.value is sentinel
        if stage == "abort-transaction":
            assert not connection.in_transaction
        else:
            assert connection.in_transaction and snapshot(connection) == prior
        assert counts(connection) == (0, 0, 0)
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")


@pytest.mark.parametrize("failure", ["outer-rollback", "commit-failure"])
def test_outer_failure_invalidates_provisional_admission(connection, failure):
    initial = admit(connection)
    before = snapshot(connection)
    with pytest.raises((RuntimeError, sqlite3.IntegrityError)):
        with write_transaction(connection):
            result = execute(connection, initial.claim_id)
            assert result.outcome is Outcome.ADMITTED
            if failure == "outer-rollback":
                raise RuntimeError("outer rollback")
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2,outstanding_question_event_id='missing' WHERE claim_id=?",
                (initial.claim_id,),
            )
    assert snapshot(connection) == before and counts(connection) == (0, 0, 0)
    assert not connection.in_transaction


@pytest.mark.parametrize("mode", ["equivalent", "conflict", "distinct", "claim-change"])
def test_separate_connections_serialize_admissions(path, mode):
    with connect_database(path) as c:
        initial = admit(c)
        values = command(c, initial.claim_id)
    attempting = Event()

    def second():
        with connect_database(path) as c:
            attempting.set()
            with write_transaction(c):
                altered = dict(values)
                if mode == "conflict":
                    altered["evaluation_run_id"] = "different"
                if mode == "distinct":
                    altered["evaluation_id"] = "distinct"
                return admit_semantic_execution(c, **altered)

    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        with write_transaction(c):
            if mode == "claim-change":
                c.execute(
                    "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                    (initial.claim_id,),
                )
            else:
                assert admit_semantic_execution(c, **values).outcome is Outcome.ADMITTED
            future = pool.submit(second)
            assert attempting.wait(5)
        if mode == "conflict":
            with pytest.raises(ExecutionAdmissionConflict):
                future.result(timeout=10)
        elif mode == "claim-change":
            with pytest.raises(PrerequisiteAnchorConflict):
                future.result(timeout=10)
        else:
            result = future.result(timeout=10)
            assert result.replayed is (mode == "equivalent")
        assert counts(c) == (
            (0, 0, 0)
            if mode == "claim-change"
            else (2, 2, 0)
            if mode == "distinct"
            else (1, 1, 0)
        )


@pytest.mark.parametrize(
    "case",
    [
        "no-transaction",
        "text",
        "foreign-keys",
        "v1",
        "kind",
        "settings",
        "target",
        "naive",
        "self-retry",
    ],
)
def test_entry_requirements_fail_without_mutation(connection, case):
    initial = admit(connection)
    values = command(connection, initial.claim_id)
    if case == "foreign-keys":
        connection.execute("PRAGMA foreign_keys=OFF")
    if case == "v1":
        connection.execute("PRAGMA user_version=1")
    if case == "text":
        connection.text_factory = bytes
    if case == "kind":
        values["question_kind"] = "J3"
    if case == "settings":
        values["settings"] = object()
    if case == "target":
        values["target"] = object()
    if case == "naive":
        values["admitted_at"] = NOW.replace(tzinfo=None)
    if case == "self-retry":
        values["retry_evaluation_id"] = "execution"
    if case != "no-transaction":
        connection.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises((ValueError, TypeError, UnsupportedDatabaseSchema)):
            admit_semantic_execution(connection, **values)
        connection.text_factory = str
        assert counts(connection) == (0, 0, 0)
    finally:
        connection.text_factory = str
        if connection.in_transaction:
            connection.execute("ROLLBACK")


def test_caller_row_factory_is_preserved(connection):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        result = admit_semantic_execution(connection, **values)
        assert result.outcome is Outcome.ADMITTED
        assert connection.row_factory is factory and connection.text_factory is str


@pytest.mark.parametrize("witness_kind", ["recorded", "interpreter-error"])
@pytest.mark.parametrize("transition", [False, True])
def test_named_retry_renews_exact_witness_without_selecting_later_success(
    connection, witness_kind, transition, monkeypatch
):
    from test_semantic_prerequisite_retry import failure_context

    initial = admit(connection)
    with write_transaction(connection):
        request = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        witness = failed(
            connection,
            request,
            **(
                {"error_json": None, "response_json": "{}"}
                if witness_kind == "interpreter-error"
                else {}
            ),
        )
        if transition:
            with corruption(connection):
                failure_context(connection, request, witness)
        later = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        record(
            connection,
            later,
            started_at=(NOW + timedelta(seconds=3)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
            response_json=response(later),
        )
        expected = assess_semantic_prerequisites(
            connection,
            target=anchor(connection, initial.claim_id),
            question_kind="J1",
            settings=Settings(),
            retry_evaluation_id=witness,
        )
        before = unchanged_claims(connection)
        result = execute(connection, initial.claim_id, retry_evaluation_id=witness)
        assert result.outcome is Outcome.ADMITTED and result.assessment == expected
        assert result.assessment.retry.evaluation_id == witness
        assert result.assessment.retry.failure_kind == (
            "RECORDED_FAILURE" if witness_kind == "recorded" else "INVALID"
        )
        assert (
            result.assessment.context is not None
            if transition
            else result.assessment.context is None
        )
        assert unchanged_claims(connection) == before
        assert (
            connection.execute(
                "SELECT count(*) FROM semantic_execution_admissions WHERE evaluation_id=?",
                (witness,),
            ).fetchone()[0]
            == 0
        )
        assert (
            read_execution_provenance(connection, evaluation_id="execution").admission
            == result.admission
        )
        values = command(connection, initial.claim_id, retry_evaluation_id=witness)
        monkeypatch.setattr(
            implementation, "assess_semantic_prerequisites", unreachable
        )
        assert admit_semantic_execution(connection, **values).replayed


def test_j2_named_retry_binds_both_required_witnesses_and_replays_original_selection(
    connection, monkeypatch
):
    initial = admit(connection)
    with write_transaction(connection):
        j1 = execute(connection, initial.claim_id, evaluation_id="j1")
        capture_fixture(connection, j1.admission)
        request = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J2"
        )
        witness = failed(connection, request)
        values = command(
            connection,
            initial.claim_id,
            question_kind="J2",
            retry_evaluation_id=witness,
            admitted_at=NOW + timedelta(seconds=25),
        )
        result = admit_semantic_execution(connection, **values)
        assert result.outcome is Outcome.ADMITTED
        assert result.admission.selected_j1_evaluation_id == "j1"
        assert result.assessment.retry.evaluation_id == witness
        stored = connection.execute(
            "SELECT selected_j1_evaluation_id,retry_evaluation_id FROM semantic_execution_admissions WHERE evaluation_id='execution'"
        ).fetchone()
        assert tuple(stored) == ("j1", witness)
        assert (
            read_execution_provenance(connection, evaluation_id="execution").admission
            == result.admission
        )
        # New history must never replace the saved admission's selected J1.
        later = admission_fixture(
            connection, initial.claim_id, at=NOW + timedelta(seconds=30)
        )
        capture_fixture(connection, later)
        monkeypatch.setattr(
            implementation, "assess_semantic_prerequisites", unreachable
        )
        replay = admit_semantic_execution(connection, **values)
        assert replay.replayed and replay.admission == result.admission


@pytest.mark.parametrize("mutation", ["stale", "failure", "unreliable", "error"])
def test_m13_j1_blockers_precede_execution_gate(connection, monkeypatch, mutation):
    initial = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, initial.claim_id)
        if mutation == "stale":
            capture_fixture(
                connection,
                source,
                observed=replace(
                    source.assessment.target_anchor, state_version=2, status="NEED_INFO"
                ),
            )
        elif mutation == "failure":
            capture_fixture(connection, source, failure="TIMEOUT")
        else:
            capture_fixture(
                connection,
                source,
                body="{}"
                if mutation == "error"
                else response(source.assessment.request, reliable=False),
            )
        expected = assess_semantic_prerequisites(
            connection,
            target=anchor(connection, initial.claim_id),
            question_kind="J2",
            settings=Settings(),
        )
        assert expected.outcome is not PrerequisiteOutcome.ELIGIBLE
        monkeypatch.setattr(implementation, "read_execution_provenance", unreachable)
        before = counts(connection)
        result = execute(connection, initial.claim_id, question_kind="J2")
        assert (
            result.assessment == expected
            and result.blocker is Blocker.PREREQUISITES_NOT_MET
        )
        assert counts(connection) == before


@pytest.mark.parametrize("stage", ["assessment", "gate", "encoding"])
def test_unexpected_dependency_errors_preserve_identity_and_caller_work(
    connection, monkeypatch, stage
):
    initial = admit(connection)
    sentinel = RuntimeError("dependency sentinel")

    def broken(*args, **kwargs):
        raise sentinel

    with write_transaction(connection):
        if stage == "gate":
            source = admission_fixture(connection, initial.claim_id)
            capture_fixture(connection, source)
        before = snapshot(connection), counts(connection)
        monkeypatch.setattr(
            implementation,
            {
                "assessment": "assess_semantic_prerequisites",
                "gate": "read_execution_provenance",
                "encoding": "encode_execution_admission",
            }[stage],
            broken,
        )
        with pytest.raises(RuntimeError) as caught:
            execute(
                connection,
                initial.claim_id,
                question_kind="J2" if stage == "gate" else "J1",
            )
        assert caught.value is sentinel and connection.in_transaction
        assert (snapshot(connection), counts(connection)) == before


def test_pending_claim_admission_and_execution_share_outer_transaction(
    connection, path
):
    from expense_approval.initial_admission import admit_initial_claim

    with write_transaction(connection):
        initial = admit_initial_claim(
            connection, operation_id=str(uuid4()), raw_input=payload(), submitted_at=NOW
        )
        result = execute(connection, initial.claim_id)
        assert result.assessment.admission.event_id == initial.event_id
        with connect_database(path) as observer:
            assert counts(observer) == (0, 0, 0)
    with connect_database(path) as observer, write_transaction(observer):
        assert counts(observer) == (1, 1, 0)
        assert (
            read_execution_provenance(observer, evaluation_id="execution").admission
            == result.admission
        )


def test_exact_legacy_creation_metadata_still_conflicts(connection):
    initial = admit(connection)
    with write_transaction(connection):
        values = command(connection, initial.claim_id)
        material = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        implementation.create_evaluation(
            connection,
            evaluation_id=values["evaluation_id"],
            claim_id=initial.claim_id,
            evidence_version=1,
            evaluation_run_id=values["evaluation_run_id"],
            question_kind="J1",
            question_revision=material.question_revision,
            model_version=material.model_version,
            expected_status=None,
            expected_state_version=1,
            started_at=values["admitted_at"],
            input_snapshot_json=material.input_snapshot_json,
        )
        with pytest.raises(ExecutionAdmissionConflict):
            admit_semantic_execution(connection, **values)
        assert counts(connection) == (1, 0, 0)
