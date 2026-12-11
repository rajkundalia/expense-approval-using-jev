"""Guarded completion through production admission; SQL only for damage fixtures."""

import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone
from fractions import Fraction
from threading import Event
from uuid import uuid4

import pytest
from test_execution_provenance import corruption, mutate_document
from test_historical_j1_reader import record
from test_revision_admission_execution import attempt
from test_revision_context import ACTIONS, NOW, payload
from test_revision_response_admission import seed_counts
from test_semantic_prerequisite_reader import admit, anchor, snapshot
from test_semantic_prerequisite_retry import failed, response

import expense_approval._semantic_execution_completion as implementation
from expense_approval._semantic_execution_codec import encode_interpretation
from expense_approval.claim_changes import correct_claim
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import complete_evaluation, get_evaluation
from expense_approval.revision_admission import RevisionCounters
from expense_approval.revision_context import RequestReason
from expense_approval.semantic_execution import (
    ExecutionCaptureConflict,
    ExecutionCompletionRequired,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
    admit_semantic_execution,
    capture_semantic_completion,
    decode_execution_capture,
    read_execution_provenance,
)
from expense_approval.semantic_execution import ExecutionProvenanceStatus as Status
from expense_approval.semantic_requests import (
    InvalidSemanticDefinition,
    MalformedClaimEvidence,
    build_semantic_request,
)
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "completion.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as c:
        yield c


def admit_execution(
    c,
    claim_id,
    *,
    identifier="execution",
    kind="J1",
    at=None,
    settings=None,
    retry=None,
):
    return admit_semantic_execution(
        c,
        evaluation_id=identifier,
        evaluation_run_id="run",
        target=anchor(c, claim_id),
        question_kind=kind,
        settings=settings or Settings(),
        admitted_at=at or NOW + timedelta(seconds=10),
        retry_evaluation_id=retry,
    ).admission


def command(admission, **changes):
    values = dict(
        evaluation_id=admission.evaluation_id,
        claim_id=admission.assessment.target_anchor.claim_id,
        completed_at=admission.admitted_at + timedelta(seconds=1),
        response_json=response(admission.assessment.request),
        failure_code=None,
    )
    values.update(changes)
    return values


def capture(c, admission, **changes):
    return capture_semantic_completion(c, **command(admission, **changes))


def all_rows(c):
    return (
        snapshot(c),
        tuple(
            c.execute(
                "SELECT * FROM semantic_execution_admissions ORDER BY 1"
            ).fetchall()
        ),
        tuple(
            c.execute("SELECT * FROM semantic_execution_captures ORDER BY 1").fetchall()
        ),
    )


def assert_pending(c, admission):
    assert get_evaluation(c, admission.evaluation_id)["completed_at"] is None
    assert (
        c.execute(
            "SELECT count(*) FROM semantic_execution_captures WHERE evaluation_id=?",
            (admission.evaluation_id,),
        ).fetchone()[0]
        == 0
    )


def unreachable(*args, **kwargs):
    pytest.fail("Historical replay reached current-state inspection")


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize(
    "material", ["reliable", "unreliable", "invalid", "unsupported", "huge-number"]
)
def test_response_capture_binds_admitted_request_exact_thresholds_and_interpretation(
    connection, kind, material
):
    initial = admit(connection)
    with write_transaction(connection):
        if kind == "J2":
            source = admit_execution(
                connection, initial.claim_id, identifier="j1", at=NOW
            )
            source_body = json.loads(response(source.assessment.request))
            answer = source_body["answers"][source.assessment.request.question_name]
            answer["confidence"] = 0.9
            labels = tuple(answer["probabilities"])
            answer["probabilities"] = {
                label: 0.9 if i == 0 else 0.1 if i == 1 else 0
                for i, label in enumerate(labels)
            }
            capture(connection, source, response_json=json.dumps(source_body))
        admitted = admit_execution(
            connection,
            initial.claim_id,
            kind=kind,
            settings=Settings(jev_min_confidence=0.8, jev_min_probability_margin=0.31),
        )
        text = response(admitted.assessment.request, reliable=material != "unreliable")
        if material == "reliable":
            body = json.loads(text)
            answer = body["answers"][admitted.assessment.request.question_name]
            answer["confidence"] = 0.8
            answer["probabilities"] = {
                label: 0.655 if i == 0 else 0.345 if i == 1 else 0
                for i, label in enumerate(answer["probabilities"])
            }
            text = json.dumps(body)
        if material == "invalid":
            text = "{}"
        elif material == "unsupported":
            value = json.loads(text)
            value["model"] = "unsupported-model"
            text = json.dumps(value)
        elif material == "huge-number":
            text = '{"unknown":1e999999}'
        # Preserve exact response text, including insignificant whitespace.
        text = " \n" + text + "\t"
        before = snapshot(connection)[:3]
        original = dict(get_evaluation(connection, admitted.evaluation_id))
        result = capture(connection, admitted, response_json=text)
        assert result.admission == admitted and not result.replayed
        value = result.capture
        assert value.response_json == text and value.failure_code is None
        assert value.observed_anchor == admitted.assessment.target_anchor
        assert (
            value.disposition is None
            and value.interpretation_revision == "j1-j2-choice-v1"
        )
        try:
            expected = InterpretedChoice(
                request=admitted.assessment.request,
                response_json=text,
                min_confidence=Fraction(4, 5),
                min_probability_margin=Fraction(31, 100),
            )
        except ResponseInterpretationError as error:
            expected = error
        assert value.interpretation_json == encode_interpretation(expected)
        if material in ("reliable", "unreliable"):
            assert expected.reliability.reliable is (material == "reliable")
        stored = get_evaluation(connection, admitted.evaluation_id)
        assert all(
            stored[key] == val
            for key, val in original.items()
            if key
            not in ("completed_at", "response_json", "error_json", "write_disposition")
        )
        assert stored["response_json"] == text and stored["write_disposition"] is None
        assert snapshot(connection)[:3] == before
        assert (
            read_execution_provenance(
                connection, evaluation_id=admitted.evaluation_id
            ).capture
            == value
        )
        document = connection.execute(
            "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id=?",
            (admitted.evaluation_id,),
        ).fetchone()[0]
        assert decode_execution_capture(document) == value
        with pytest.raises(FrozenInstanceError):
            result.replayed = True
        with pytest.raises(ExecutionCompletionRequired):
            complete_evaluation(connection, **command(admitted, response_json=text))


@pytest.mark.parametrize(
    "code",
    [
        "TIMEOUT",
        "CONNECTION_ERROR",
        "PROVIDER_ERROR",
        "INVALID_RESPONSE",
        "REMOTE_OUTCOME_UNKNOWN",
    ],
)
def test_sanitized_failure_channel_has_no_semantic_interpretation(
    connection, code, monkeypatch
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        monkeypatch.setattr(implementation, "InterpretedChoice", unreachable)
        before = snapshot(connection)[:3]
        result = capture(connection, admitted, response_json=None, failure_code=code)
        assert result.capture.failure_code == code
        assert (
            result.capture.interpretation_json
            is result.capture.interpretation_revision
            is None
        )
        assert json.loads(get_evaluation(connection, "execution")["error_json"]) == {
            "code": code
        }
        assert snapshot(connection)[:3] == before
        assert (
            read_execution_provenance(connection, evaluation_id="execution").capture
            == result.capture
        )
        assert capture(
            connection, admitted, response_json=None, failure_code=code
        ).replayed


@pytest.mark.parametrize(
    "change", ["status", "state", "revision", "cancel", "restriction", "processable"]
)
@pytest.mark.parametrize("failure", [False, True])
def test_completion_observation_and_stale_disposition_preserve_all_claim_state(
    connection, change, failure
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        if change == "revision":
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
                raw_input=payload(employee_justification="Changed"),
                occurred_at=NOW + timedelta(seconds=20),
            )
            assert changed.outcome == "ACCEPTED"
        else:
            status = {
                "status": "NEED_INFO",
                "state": None,
                "cancel": "CANCELLED",
                "restriction": "POLICY_RESTRICTION",
                "processable": "PROCESSABLE",
            }[change]
            connection.execute(
                "UPDATE claims SET status=?,state_version=2 WHERE claim_id=?",
                (status, initial.claim_id),
            )
        expected_anchor = anchor(connection, initial.claim_id)
        before = snapshot(connection)[:3]
        result = capture(
            connection,
            admitted,
            **({"response_json": None, "failure_code": "TIMEOUT"} if failure else {}),
        )
        assert result.capture.observed_anchor == expected_anchor
        assert (
            result.capture.disposition
            == get_evaluation(connection, "execution")["write_disposition"]
            == "STALE"
        )
        assert snapshot(connection)[:3] == before
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=state_version+1 WHERE claim_id=?",
            (initial.claim_id,),
        )
        assert (
            read_execution_provenance(connection, evaluation_id="execution").capture
            == result.capture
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
def test_completion_preserves_counted_response_context_and_consumption(
    connection, reason
):
    event, context = seed_counts(connection, reason, RevisionCounters(0, 0, 0, 0))
    with write_transaction(connection):
        accepted = attempt(connection, event, context, action=ACTIONS[reason])
        admitted = admit_execution(
            connection, accepted.claim_id, at=NOW + timedelta(days=1)
        )
        before = snapshot(connection)[:3]
        result = capture(connection, admitted)
        assert result.capture.disposition is None
        assert snapshot(connection)[:3] == before
        assert (
            result.admission.assessment.context.context.consumption.admission_event_id
            == accepted.event_id
        )
        assert (
            read_execution_provenance(connection, evaluation_id="execution").capture
            == result.capture
        )


@pytest.mark.parametrize("failure", [False, True])
def test_durable_replay_uses_original_observation_and_instant_before_current_checks(
    connection, path, monkeypatch, failure
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        values = command(
            admitted,
            **({"response_json": None, "failure_code": "TIMEOUT"} if failure else {}),
        )
        first = capture_semantic_completion(connection, **values)
    with write_transaction(connection):
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (initial.claim_id,),
        )
        other = insert_initial_claim(
            connection,
            raw_input=payload(
                invoice_number="allowance",
                requested_reimbursement="30000",
                invoice_item_amount="30000",
            ),
            submitted_at=NOW,
        )
        connection.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (other,),
        )
    monkeypatch.setattr(implementation, "_acquire_current_evidence", unreachable)
    with connect_database(path) as c, write_transaction(c):
        before = all_rows(c)
        values["completed_at"] = values["completed_at"].astimezone(
            timezone(timedelta(hours=5, minutes=30))
        )
        again = capture_semantic_completion(c, **values)
        assert (
            again.replayed
            and again.capture == first.capture
            and again.admission == first.admission
        )
        assert again.capture.disposition is None and all_rows(c) == before


@pytest.mark.parametrize("change", ["time", "text", "whitespace", "channel", "owner"])
def test_conflicting_completion_replay_is_nonmutating(connection, change):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        capture(connection, admitted)
        values = command(admitted)
        if change == "time":
            values["completed_at"] += timedelta(microseconds=1)
        elif change == "text":
            values["response_json"] = "{}"
        elif change == "whitespace":
            values["response_json"] += " "
        elif change == "channel":
            values.update(response_json=None, failure_code="TIMEOUT")
        else:
            values["claim_id"] = "another"
        before = all_rows(connection)
        with pytest.raises(ExecutionCaptureConflict):
            capture_semantic_completion(connection, **values)
        assert all_rows(connection) == before


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("stale", [False, True])
def test_completion_timestamp_order_even_when_stale(
    connection, offset, stale, monkeypatch
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        if stale:
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                (initial.claim_id,),
            )
        at = admitted.admitted_at + timedelta(microseconds=offset)
        if offset < 0:
            monkeypatch.setattr(
                implementation, "_acquire_current_evidence", unreachable
            )
            before = all_rows(connection)
            with pytest.raises(ValueError, match="precedes"):
                capture(connection, admitted, completed_at=at)
            assert all_rows(connection) == before
        else:
            result = capture(connection, admitted, completed_at=at)
            assert result.capture.completed_at == at
            assert result.capture.disposition == ("STALE" if stale else None)


@pytest.mark.parametrize("completed", [False, True])
def test_legacy_evaluation_cannot_acquire_capture_provenance(connection, completed):
    initial = admit(connection)
    with write_transaction(connection):
        request = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        identifier = (
            failed(connection, request) if completed else record(connection, request)
        )
        before = all_rows(connection)
        with pytest.raises(ExecutionCaptureConflict):
            capture_semantic_completion(
                connection,
                evaluation_id=identifier,
                claim_id=initial.claim_id,
                completed_at=NOW + timedelta(seconds=1),
                response_json=None,
                failure_code="TIMEOUT",
            )
        assert all_rows(connection) == before


def test_completed_unattested_cannot_be_repaired_even_for_exact_input(connection):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        result = capture(connection, admitted)
        with corruption(connection):
            connection.execute(
                "DELETE FROM semantic_execution_captures WHERE evaluation_id='execution'"
            )
        before = all_rows(connection)
        assert (
            read_execution_provenance(connection, evaluation_id="execution").status
            is Status.COMPLETED_UNATTESTED
        )
        with pytest.raises(ExecutionCaptureConflict):
            capture(connection, admitted)
        with pytest.raises(ExecutionCompletionRequired):
            complete_evaluation(connection, **command(admitted))
        assert all_rows(connection) == before and result.capture is not None


@pytest.mark.parametrize(
    "damage",
    [
        "admission-opaque",
        "capture-opaque",
        "interpretation-opaque",
        "interpretation-missing",
        "interpretation-contradictory",
        "association",
        "chronology-and-opaque",
    ],
)
def test_fail_closed_replay_and_integrity_before_unsupported(connection, damage):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        result = capture(connection, admitted)
        if damage == "admission-opaque":
            mutate_document(
                connection,
                "semantic_execution_admissions",
                "execution",
                lambda v: v.update(version=99),
            )
        elif damage == "capture-opaque":
            mutate_document(
                connection,
                "semantic_execution_captures",
                "execution",
                lambda v: v.update(version=99),
            )
        elif damage.startswith("interpretation"):

            def mutate(v):
                fields = v["value"]["fields"]
                if damage == "interpretation-opaque":
                    fields["interpretation_revision"] = "future"
                elif damage == "interpretation-missing":
                    fields["interpretation_revision"] = None
                else:
                    fields["interpretation_json"] = (
                        '{"status":"INTERPRETATION_ERROR","kind":"INVALID","reason":"MISSING_FIELD"}'
                    )

            mutate_document(
                connection, "semantic_execution_captures", "execution", mutate
            )
        elif damage == "association":
            with corruption(connection):
                connection.execute(
                    "UPDATE evaluations SET evaluation_run_id='different' WHERE evaluation_id='execution'"
                )
        else:
            mutate_document(
                connection,
                "semantic_execution_captures",
                "execution",
                lambda v: v.update(version=99),
            )
            with corruption(connection):
                connection.execute(
                    "UPDATE evaluations SET completed_at=? WHERE evaluation_id='execution'",
                    ((admitted.admitted_at - timedelta(microseconds=1)).isoformat(),),
                )
        before = all_rows(connection)
        error = (
            UnsupportedExecutionProvenance
            if damage in ("admission-opaque", "capture-opaque", "interpretation-opaque")
            else MalformedExecutionProvenance
        )
        with pytest.raises(error):
            capture(connection, admitted)
        with pytest.raises(ExecutionCompletionRequired):
            complete_evaluation(connection, **command(admitted))
        assert all_rows(connection) == before and result.capture is not None


@pytest.mark.parametrize("damage", ["opaque", "contradiction", "missing-witness"])
def test_first_completion_corroborates_admission_before_writing(connection, damage):
    initial = admit(connection)
    with write_transaction(connection):
        source = admit_execution(connection, initial.claim_id, identifier="j1", at=NOW)
        capture(connection, source)
        admitted = admit_execution(connection, initial.claim_id, kind="J2")
        if damage == "opaque":
            mutate_document(
                connection,
                "semantic_execution_admissions",
                "execution",
                lambda v: v.update(version=99),
            )
        elif damage == "contradiction":
            with corruption(connection):
                connection.execute(
                    "UPDATE evaluations SET evaluation_run_id='different' WHERE evaluation_id='execution'"
                )
        else:
            saved_witness = connection.execute(
                "SELECT * FROM semantic_execution_captures WHERE evaluation_id='j1'"
            ).fetchone()
            connection.execute("PRAGMA defer_foreign_keys=ON")
            with corruption(connection):
                connection.execute(
                    "DELETE FROM semantic_execution_captures WHERE evaluation_id='j1'"
                )
        before = all_rows(connection)
        with pytest.raises(
            UnsupportedExecutionProvenance
            if damage == "opaque"
            else MalformedExecutionProvenance
        ):
            capture(connection, admitted)
        assert all_rows(connection) == before
        if damage == "missing-witness":
            connection.execute(
                "INSERT INTO semantic_execution_captures VALUES (?,?,?,?)",
                tuple(saved_witness),
            )


@pytest.mark.parametrize(
    "stage",
    [
        "update-ignore",
        "update-abort",
        "capture-ignore",
        "capture-abort",
        "capture-rollback",
        "encoding",
        "interpretation",
        "readback",
    ],
)
def test_atomicity_local_savepoint_and_original_exception_identity(
    connection, monkeypatch, stage
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
    sentinel = RuntimeError("original dependency failure")

    def broken(*args, **kwargs):
        raise sentinel

    if stage.startswith(("capture-", "update-")):
        table = (
            "evaluations"
            if stage.startswith("update-")
            else "semantic_execution_captures"
        )
        action = "UPDATE" if table == "evaluations" else "INSERT"
        failure = stage.split("-")[1].upper()
        raiser = (
            "RAISE(IGNORE)"
            if failure == "IGNORE"
            else f"RAISE({'ROLLBACK' if failure == 'ROLLBACK' else 'ABORT'}, 'injected failure')"
        )
        connection.execute(
            f"CREATE TEMP TRIGGER injected BEFORE {action} ON main.{table} BEGIN SELECT {raiser}; END"
        )
    elif stage == "encoding":
        monkeypatch.setattr(implementation, "encode_execution_capture", broken)
    elif stage == "interpretation":
        monkeypatch.setattr(implementation, "InterpretedChoice", broken)
    else:
        real = implementation._one

        def readback(c, sql, parameters):
            if sql.startswith("SELECT * FROM semantic_execution_captures"):
                raise sentinel
            return real(c, sql, parameters)

        monkeypatch.setattr(implementation, "_one", readback)
    connection.execute("BEGIN IMMEDIATE")
    try:
        insert_initial_claim(
            connection, raw_input=payload(invoice_number="prior-work"), submitted_at=NOW
        )
        before = all_rows(connection)
        with pytest.raises((RuntimeError, sqlite3.IntegrityError)) as caught:
            capture(connection, admitted)
        if stage in ("encoding", "interpretation", "readback"):
            assert caught.value is sentinel
        assert_pending(connection, admitted)
        if stage == "capture-rollback":
            assert not connection.in_transaction
        else:
            assert connection.in_transaction and all_rows(connection) == before
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "kind", ["outer-rollback", "caller-savepoint", "commit-failure"]
)
def test_outer_transaction_failure_invalidates_provisional_capture(connection, kind):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
    before = all_rows(connection)
    reached_end = False
    if kind == "caller-savepoint":
        with write_transaction(connection):
            connection.execute("SAVEPOINT caller_scope")
            result = capture(connection, admitted)
            connection.execute("ROLLBACK TO caller_scope")
            connection.execute("RELEASE caller_scope")
            assert result.capture is not None
    else:
        with pytest.raises(
            RuntimeError if kind == "outer-rollback" else sqlite3.IntegrityError
        ):
            with write_transaction(connection):
                result = capture(connection, admitted)
                assert result.capture is not None
                if kind == "outer-rollback":
                    raise RuntimeError("outer failure")
                connection.execute(
                    "UPDATE claims SET status='CANCELLED',state_version=2,outstanding_question_event_id='missing' WHERE claim_id=?",
                    (initial.claim_id,),
                )
                reached_end = True
        if kind == "commit-failure":
            assert reached_end
    assert all_rows(connection) == before and not connection.in_transaction


@pytest.mark.parametrize(
    "mode", ["equivalent", "conflict", "claim-before", "claim-after", "first-rollback"]
)
def test_separate_connections_serialize_completion_and_claim_changes(path, mode):
    with connect_database(path) as c:
        initial = admit(c)
        with write_transaction(c):
            admitted = admit_execution(c, initial.claim_id)
    started = Event()

    def second():
        with connect_database(path) as c:
            started.set()
            with write_transaction(c):
                if mode == "claim-after":
                    c.execute(
                        "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                        (initial.claim_id,),
                    )
                    return None
                return capture(
                    c,
                    admitted,
                    **({"response_json": "{}"} if mode == "conflict" else {}),
                )

    with ThreadPoolExecutor(max_workers=1) as pool, connect_database(path) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if mode == "claim-before":
                c.execute(
                    "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                    (initial.claim_id,),
                )
            else:
                capture(c, admitted)
            future = pool.submit(second)
            assert started.wait(5)
            c.execute("ROLLBACK" if mode == "first-rollback" else "COMMIT")
            if mode == "conflict":
                with pytest.raises(ExecutionCaptureConflict):
                    future.result(timeout=10)
            else:
                result = future.result(timeout=10)
                if mode != "claim-after":
                    assert result.replayed is (mode == "equivalent")
                    assert result.capture.disposition == (
                        "STALE" if mode == "claim-before" else None
                    )
            with write_transaction(c):
                saved = read_execution_provenance(c, evaluation_id="execution")
                assert saved.status is Status.CAPTURED
                assert saved.capture.disposition == (
                    "STALE" if mode == "claim-before" else None
                )
        finally:
            if c.in_transaction:
                c.execute("ROLLBACK")


@pytest.mark.parametrize(
    "response_json,failure_code",
    [
        (None, None),
        ("{}", "TIMEOUT"),
        ("[]", None),
        ('{"a":1,"a":2}', None),
        ('{"n":NaN}', None),
        ("invalid", None),
        (4, None),
        (None, "secret-provider-message"),
    ],
)
def test_invalid_completion_channels_rejected_without_mutation(
    connection, response_json, failure_code
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        before = all_rows(connection)
        with pytest.raises((ValueError, TypeError)):
            capture(
                connection,
                admitted,
                response_json=response_json,
                failure_code=failure_code,
            )
        assert all_rows(connection) == before


@pytest.mark.parametrize(
    "case",
    [
        "no-transaction",
        "foreign-keys",
        "text",
        "schema",
        "naive",
        "missing",
        "owner",
        "target-damaged",
    ],
)
def test_entry_requirements_and_current_anchor_integrity(connection, case):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
    values = command(admitted)
    if case == "foreign-keys":
        connection.execute("PRAGMA foreign_keys=OFF")
    elif case == "text":
        connection.text_factory = bytes
    elif case == "schema":
        connection.execute("PRAGMA user_version=1")
    elif case == "naive":
        values["completed_at"] = NOW.replace(tzinfo=None)
    elif case == "missing":
        values["evaluation_id"] = "missing"
    elif case == "owner":
        values["claim_id"] = "other"
    if case != "no-transaction":
        connection.execute("BEGIN IMMEDIATE")
    try:
        if case == "target-damaged":
            connection.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2,current_evidence_version=999 WHERE claim_id=?",
                (initial.claim_id,),
            )
        error = (
            LookupError
            if case == "missing"
            else ExecutionCaptureConflict
            if case == "owner"
            else MalformedClaimEvidence
            if case == "target-damaged"
            else ValueError
        )
        with pytest.raises(error):
            capture_semantic_completion(connection, **values)
        connection.text_factory = str
        assert_pending(connection, admitted)
    finally:
        connection.text_factory = str
        if connection.in_transaction:
            connection.execute("ROLLBACK")


def test_caller_factories_and_pending_outer_writes_preserved(connection, path):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
    with write_transaction(connection):
        before = snapshot(connection)[:3]

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        result = capture(connection, admitted)
        assert (
            connection.row_factory is factory
            and connection.text_factory is str
            and connection.in_transaction
        )
        connection.row_factory = None
        assert snapshot(connection)[:3] == before
        with connect_database(path) as observer:
            assert_pending(observer, admitted)
    with connect_database(path) as c, write_transaction(c):
        assert (
            read_execution_provenance(c, evaluation_id="execution").capture
            == result.capture
        )


@pytest.mark.parametrize(
    "error",
    [
        MemoryError("resource"),
        sqlite3.OperationalError("sqlite"),
        InvalidSemanticDefinition("definition"),
    ],
)
@pytest.mark.parametrize(
    "location",
    ["read_execution_provenance", "_acquire_current_evidence", "InterpretedChoice"],
)
def test_dependency_failure_preserves_exception_identity_and_pending_work(
    connection, monkeypatch, error, location
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        insert_initial_claim(
            connection,
            raw_input=payload(invoice_number="earlier-work"),
            submitted_at=NOW,
        )
        before = all_rows(connection)

        def fail(*args, **kwargs):
            raise error

        monkeypatch.setattr(implementation, location, fail)
        with pytest.raises(type(error)) as caught:
            capture(connection, admitted)
        assert caught.value is error and connection.in_transaction
        assert all_rows(connection) == before


def test_new_capture_retains_original_thresholds_and_supports_separate_j2_reassessment(
    connection,
):
    initial = admit(connection)
    with write_transaction(connection):
        source = admit_execution(
            connection,
            initial.claim_id,
            identifier="j1",
            settings=Settings(jev_min_confidence=0.9),
        )
        captured = capture(connection, source)
        expected = InterpretedChoice(
            request=source.assessment.request,
            response_json=captured.capture.response_json,
            min_confidence=Fraction(9, 10),
            min_probability_margin=Fraction(3, 10),
        )
        assert not expected.reliability.reliable
        assert captured.capture.interpretation_json == encode_interpretation(expected)
        j2 = admit_execution(
            connection, initial.claim_id, kind="J2", at=NOW + timedelta(seconds=20)
        )
        assert j2.selected_j1_evaluation_id == "j1"
        assert j2.assessment.historical_j1.interpreted_result.reliability.reliable
        result = capture(connection, j2)
        assert (
            read_execution_provenance(connection, evaluation_id="execution").capture
            == result.capture
        )
        assert (
            read_execution_provenance(connection, evaluation_id="j1").capture
            == captured.capture
        )


@pytest.mark.parametrize("contradiction", [False, True])
def test_selected_j1_capture_recorroborated_with_chronology_precedence(
    connection, contradiction
):
    initial = admit(connection)
    with write_transaction(connection):
        source = admit_execution(connection, initial.claim_id, identifier="j1", at=NOW)
        capture(connection, source)
        admitted = admit_execution(connection, initial.claim_id, kind="J2")
        mutate_document(
            connection,
            "semantic_execution_captures",
            "j1",
            lambda v: v.update(version=99),
        )
        if contradiction:
            with corruption(connection):
                connection.execute(
                    "UPDATE evaluations SET completed_at=? WHERE evaluation_id='j1'",
                    ((admitted.admitted_at + timedelta(seconds=1)).isoformat(),),
                )
        before = all_rows(connection)
        with pytest.raises(
            MalformedExecutionProvenance
            if contradiction
            else UnsupportedExecutionProvenance
        ):
            capture(connection, admitted)
        assert all_rows(connection) == before


def test_first_capture_does_not_renew_allowance_or_reselect_j1(connection, monkeypatch):
    initial = admit(connection)
    with write_transaction(connection):
        source = admit_execution(connection, initial.claim_id, identifier="j1", at=NOW)
        capture(connection, source)
        admitted = admit_execution(connection, initial.claim_id, kind="J2")
        other = insert_initial_claim(
            connection,
            raw_input=payload(
                invoice_number="consumed",
                invoice_item_amount="30000",
                requested_reimbursement="30000",
            ),
            submitted_at=NOW,
        )
        connection.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (other,),
        )
        # Later pending J1 history would block a fresh J2 assessment.
        later = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        record(connection, later, started_at=(NOW + timedelta(seconds=15)).isoformat())
        monkeypatch.setattr(
            "expense_approval.semantic_prerequisites.assess_semantic_prerequisites",
            unreachable,
        )
        monkeypatch.setattr(
            "expense_approval.historical_j1.resolve_historical_j1", unreachable
        )
        monkeypatch.setattr(
            "expense_approval.candidate_allowance.assess_candidate_allowance",
            unreachable,
        )
        before = snapshot(connection)[:3]
        result = capture(connection, admitted)
        assert result.capture.disposition is None
        assert result.admission.selected_j1_evaluation_id == "j1"
        assert snapshot(connection)[:3] == before


@pytest.mark.parametrize(
    "position", ["metadata", "confidence", "probability", "missing-fields"]
)
def test_large_integer_response_survives_capture_historical_decode_and_replay(
    connection, path, position
):
    initial = admit(connection)
    limit = sys.get_int_max_str_digits()
    token = "9" * 5000
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        body = json.loads(response(admitted.assessment.request))
        if position == "missing-fields":
            body = {"metadata": "LONG_INTEGER"}
        elif position == "metadata":
            body["metadata"] = {"nested": ["LONG_INTEGER"]}
        else:
            answer = body["answers"][admitted.assessment.request.question_name]
            if position == "confidence":
                answer["confidence"] = "LONG_INTEGER"
            else:
                answer["probabilities"][answer["choice"]] = "LONG_INTEGER"
        text = " \n" + json.dumps(body).replace('"LONG_INTEGER"', token) + "\t"
        assert connection.execute("SELECT json_valid(?)", (text,)).fetchone()[0] == 1
        try:
            findings = InterpretedChoice(
                request=admitted.assessment.request,
                response_json=text,
                min_confidence=admitted.assessment.min_confidence,
                min_probability_margin=admitted.assessment.min_probability_margin,
            )
        except ResponseInterpretationError as error:
            findings = error
        if position == "metadata":
            assert type(findings) is InterpretedChoice
        else:
            assert (findings.kind, findings.reason) == (
                ("INVALID", "MISSING_FIELD")
                if position == "missing-fields"
                else ("UNSUPPORTED", "NUMBER_REPRESENTATION_UNSUPPORTED")
            )
        before = snapshot(connection)[:3]
        result = capture(connection, admitted, response_json=text)
        assert result.capture.response_json == text
        assert result.capture.interpretation_json == encode_interpretation(findings)
        assert get_evaluation(connection, "execution")["response_json"] == text
        stored = connection.execute(
            "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id='execution'"
        ).fetchone()[0]
        assert decode_execution_capture(stored) == result.capture
        assert (
            read_execution_provenance(connection, evaluation_id="execution").capture
            == result.capture
        )
        assert snapshot(connection)[:3] == before
    with connect_database(path) as c, write_transaction(c):
        before = all_rows(c)
        historical = read_execution_provenance(c, evaluation_id="execution")
        assert (
            historical.status is Status.CAPTURED
            and historical.capture == result.capture
        )
        replay = capture(c, admitted, response_json=text)
        assert replay.replayed and replay.capture == result.capture
        assert all_rows(c) == before
    assert sys.get_int_max_str_digits() == limit


def test_opaque_response_fix_preserves_strict_json_and_typed_provenance_validation(
    connection,
):
    initial = admit(connection)
    with write_transaction(connection):
        admitted = admit_execution(connection, initial.claim_id)
        result = capture(connection, admitted)
        for invalid in ("[]", '{"x":NaN}', '{"x":1,"x":2}'):
            with pytest.raises(ValueError):
                replace(result.capture, response_json=invalid)
        with pytest.raises(ValueError):
            replace(result.capture, interpretation_json='{"status":1,"status":2}')
        stored = connection.execute(
            "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id='execution'"
        ).fetchone()[0]
        for version in (True, "1"):
            document = json.loads(stored)
            document["version"] = version
            with pytest.raises(MalformedExecutionProvenance):
                decode_execution_capture(json.dumps(document))
