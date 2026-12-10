"""Serialized ownership, cross-claim balances and transaction failures."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_final_processing import balance, finalize, handoff, read
from test_final_processing import connection as _connection_fixture
from test_final_processing import path as _path_fixture
from test_j1_application import captured as captured_j1
from test_semantic_prerequisite_reader import admit, snapshot

from expense_approval import _final_processing_store as store
from expense_approval import final_processing as app
from expense_approval.database import connect_database, write_transaction

connection = _connection_fixture
path = _path_fixture


def test_nested_transaction_rejected_without_touching_caller_work(connection):
    h = handoff(connection)
    with write_transaction(connection):
        saved = snapshot(connection)
        with pytest.raises(ValueError, match="nesting"):
            finalize(connection, h)
        assert connection.in_transaction
        assert snapshot(connection) == saved


@pytest.mark.parametrize("same_claim", [True, False])
def test_writers_serialize_before_authority_and_consumption(
    path, same_claim, monkeypatch
):
    with connect_database(path) as c:
        initial = admit(
            c,
            invoice_number=str(uuid4()),
            invoice_item_amount="20000",
            requested_reimbursement="20000",
        )
        captured_j1(c, existing_claim_id=initial.claim_id)
        first = handoff(c, claim_id=initial.claim_id)
        if same_claim:
            second = first
        else:
            other = admit(
                c,
                invoice_number=str(uuid4()),
                invoice_item_amount="20000",
                requested_reimbursement="20000",
            )
            captured_j1(c, existing_claim_id=other.claim_id)
            second = handoff(c, claim_id=other.claim_id)
    entered, release, second_called = Event(), Event(), Event()
    original = store._run

    def held(c, command):
        if not entered.is_set():
            entered.set()
            assert release.wait(15)
        return original(c, command)

    monkeypatch.setattr(store, "_run", held)

    def run(h, mark=False):
        with connect_database(path) as c:
            c.execute("PRAGMA busy_timeout=15000")
            if mark:
                second_called.set()
            return finalize(c, h)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(run, first)
        assert entered.wait(10)
        b = pool.submit(run, second, True)
        assert second_called.wait(10)
        release.set()
        one, two = a.result(timeout=30), b.result(timeout=30)
    assert one.record.outcome is app.FinalOutcome.PROCESSABLE
    if same_claim:
        assert two.kind is app.FinalReturnKind.CANONICAL_RETURN
        assert two.record == one.record
    else:
        assert two.record.reason == "FINAL_ALLOWANCE_EXCEEDED"
    with connect_database(path) as c:
        assert balance(c) == 20000
        assert read(c, one.record) == one.record


def test_second_writer_cannot_enter_while_external_writer_holds_lock(path):
    with connect_database(path) as first, connect_database(path) as second:
        h = handoff(first)
        second.execute("PRAGMA busy_timeout=0")
        with write_transaction(first):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                finalize(second, h)
        assert not second.in_transaction
        assert balance(first) == 0


def test_receipt_insert_failure_rolls_back_terminal_state(connection):
    h = handoff(connection)
    connection.execute(
        "CREATE TEMP TRIGGER fail_final BEFORE INSERT ON main.claim_events WHEN NEW.event_kind='FINAL_PROCESSING_RECORDED' BEGIN SELECT RAISE(ABORT,'final insert failed'); END"
    )
    saved = snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError, match="final insert failed"):
        finalize(connection, h)
    assert snapshot(connection) == saved
    assert not connection.in_transaction
    assert balance(connection) == 0


def test_commit_failure_rolls_back_every_effect(connection, monkeypatch):
    h = handoff(connection)
    original = store._persist

    def deferred_failure(c, record):
        result = original(c, record)
        c.execute(
            "UPDATE claims SET outstanding_question_event_id='missing-question' WHERE claim_id=?",
            (h.after.anchor.claim_id,),
        )
        return result

    monkeypatch.setattr(store, "_persist", deferred_failure)
    saved = snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        finalize(connection, h)
    assert snapshot(connection) == saved
    assert not connection.in_transaction
    assert balance(connection) == 0


def test_unexpected_dependencies_propagate_without_receipt(connection, monkeypatch):
    h = handoff(connection)
    failure = RuntimeError("dependency sentinel")

    def fail(*a, **k):
        raise failure

    monkeypatch.setattr(store, "_observe_financial", fail)
    saved = snapshot(connection)
    with pytest.raises(RuntimeError) as raised:
        finalize(connection, h)
    assert raised.value is failure
    assert snapshot(connection) == saved


@pytest.mark.parametrize("field", ["before", "command"])
def test_final_history_cannot_hide_known_ownership_behind_unsupported_version(
    connection,
    field,
):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = 99
        node = body["record"]["fields"][field]["fields"]
        node["anchor" if field == "before" else "target"]["fields"]["claim_id"] = (
            "wrong-owner"
        )
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)


def test_duplicate_canonical_headers_precede_unsupported_nested_evidence(connection):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection):
        body = json.loads(app.encode_final_processing(r))
        identifier = str(uuid4())
        fields = body["record"]["fields"]
        fields["command"]["fields"]["operation_id"] = identifier
        fields["terminal_decision_event_id"] = identifier
        fields["handoff"]["fields"]["issued_question"] = {
            "record": "J2SemanticQuestion",
            "fields": {
                "event_id": "opaque",
                "catalog_revision": "future",
                "category": None,
                "text": "opaque",
                "anchor": None,
            },
        }
        connection.execute(
            "INSERT INTO claim_events SELECT ?,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,? FROM claim_events WHERE event_id=?",
            (identifier, json.dumps(body), r.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)
