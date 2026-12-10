"""Residual terminal projection proof and controlled full-history outcomes."""

import json

import pytest
from test_execution_provenance import corruption
from test_final_processing import connection as _connection_fixture
from test_final_processing import finalize, handoff, read
from test_final_processing import path as _path_fixture
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _final_processing_history as history
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval.database import write_transaction
from expense_approval.settings import Settings

connection = _connection_fixture
path = _path_fixture


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "opaque_missing",
        "state_version",
        "revision_id",
        "evidence_version",
        "status",
    ],
)
def test_f2a_opaque_terminal_coordinates_are_corroborated(connection, damage):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = 99
        coordinates = body["record"]["fields"]["after"]["fields"]["anchor"]["fields"]
        status = r.after.anchor.status
        if damage == "opaque_missing":
            del coordinates["state_version"]
        elif damage in ("state_version", "evidence_version"):
            coordinates[damage] += 1
        elif damage == "revision_id":
            coordinates[damage] = "unrelated-revision"
        elif damage == "status":
            status = coordinates["status"] = "HUMAN_REVIEW"
        connection.execute(
            "UPDATE claim_events SET details_json=?,to_status=? WHERE event_id=?",
            (json.dumps(body), status, r.command.operation_id),
        )
    saved = snapshot(connection)
    if damage in (None, "opaque_missing"):
        result = finalize(connection, h)
        assert result.kind is app.FinalReturnKind.EXISTING_PROCESSABLE
        assert result.existing.provenance is app.ProvenanceSupport.UNSUPPORTED
        with pytest.raises(app.UnsupportedFinalProcessingHistory):
            read(connection, r)
    else:
        with pytest.raises(app.MalformedFinalProcessingHistory):
            finalize(connection, h)
        with pytest.raises(app.MalformedFinalProcessingHistory):
            read(connection, r)
    assert snapshot(connection) == saved


def history_pair(connection):
    h = handoff(connection)
    audit = finalize(connection, h, settings=Settings(jev_min_confidence=0.8)).record
    canonical = finalize(connection, h).record
    return h, audit, canonical


def audit_first(monkeypatch, audit):
    # Exercise continuation independently of SQLite's unspecified row ordering.
    original = history._inventory

    def ordered(*args, **kwargs):
        records, canonical, unsupported = original(*args, **kwargs)
        return (
            tuple(
                sorted(
                    records,
                    key=lambda r: r.command.operation_id != audit.command.operation_id,
                )
            ),
            canonical,
            unsupported,
        )

    monkeypatch.setattr(history, "_inventory", ordered)


@pytest.mark.parametrize(
    "unsupported_type",
    [app.UnsupportedFinalProcessingHistory, j2.UnsupportedJ2ApplicationHistory],
)
@pytest.mark.parametrize("entry", ["new", "read", "replay"])
def test_f2b_controlled_unsupported_finishes_inventory_inspection(
    connection, monkeypatch, unsupported_type, entry
):
    h, audit, canonical = history_pair(connection)
    audit_first(monkeypatch, audit)
    visits = []
    original = history._full

    def checked(c, record):
        visits.append(record.command.operation_id)
        if record == audit:
            raise unsupported_type("controlled unsupported dependency")
        return original(c, record)

    monkeypatch.setattr(history, "_full", checked)
    saved = snapshot(connection)
    if entry == "new":
        result = finalize(connection, h)
        assert result.kind is app.FinalReturnKind.EXISTING_PROCESSABLE
        assert result.existing.provenance is app.ProvenanceSupport.UNSUPPORTED
    else:
        with pytest.raises(app.UnsupportedFinalProcessingHistory):
            if entry == "read":
                read(connection, canonical)
            else:
                finalize(connection, h, operation_id=canonical.command.operation_id)
    assert visits == [audit.command.operation_id, canonical.command.operation_id]
    assert snapshot(connection) == saved


@pytest.mark.parametrize(
    "unsupported_type",
    [app.UnsupportedFinalProcessingHistory, j2.UnsupportedJ2ApplicationHistory],
)
@pytest.mark.parametrize(
    "failure_type", [app.MalformedFinalProcessingHistory, RuntimeError]
)
@pytest.mark.parametrize("entry", ["new", "read"])
def test_f2b_later_integrity_or_unexpected_failure_is_never_hidden(
    connection, monkeypatch, unsupported_type, failure_type, entry
):
    h, audit, canonical = history_pair(connection)
    audit_first(monkeypatch, audit)
    failure = failure_type("later dependency sentinel")
    visits = []

    def checked(c, record):
        visits.append(record.command.operation_id)
        if record == audit:
            raise unsupported_type("controlled unsupported dependency")
        raise failure

    monkeypatch.setattr(history, "_full", checked)
    saved = snapshot(connection)
    with pytest.raises(failure_type) as raised:
        if entry == "new":
            finalize(connection, h)
        else:
            read(connection, canonical)
    assert raised.value is failure
    assert visits == [audit.command.operation_id, canonical.command.operation_id]
    assert snapshot(connection) == saved


def test_f2b_explicit_full_history_unsupported_branch_qualifies_existing_return(
    connection, monkeypatch
):
    from expense_approval import semantic_execution as execution

    h = handoff(connection)
    canonical = finalize(connection, h).record
    original = execution.read_execution_provenance
    visits = []

    def final_dependency(c, *, evaluation_id):
        if evaluation_id == h.command.evaluation_id:
            visits.append(evaluation_id)
            return execution.ExecutionProvenanceLookup(
                evaluation_id, execution.ExecutionProvenanceStatus.UNSUPPORTED
            )
        return original(c, evaluation_id=evaluation_id)

    # Drive _full's explicit final-dependency branch, preserving earlier static
    # historical-reader bindings and their already-corroborated source premise.
    monkeypatch.setattr(execution, "read_execution_provenance", final_dependency)
    with (
        write_transaction(connection),
        pytest.raises(app.UnsupportedFinalProcessingHistory),
    ):
        history._full(connection, canonical)
    assert visits
    visits.clear()
    saved = snapshot(connection)
    result = finalize(connection, h)
    assert result.kind is app.FinalReturnKind.EXISTING_PROCESSABLE
    assert result.existing.provenance is app.ProvenanceSupport.UNSUPPORTED
    assert visits
    assert snapshot(connection) == saved


def test_f2b_unsupported_restriction_history_does_not_gain_existing_processable_return(
    connection, monkeypatch
):
    from test_j1_application_execution import consume

    h = handoff(connection)
    consume(connection)
    canonical = finalize(connection, h).record
    assert canonical.outcome is app.FinalOutcome.POLICY_RESTRICTION

    def unsupported(*a, **k):
        raise app.UnsupportedFinalProcessingHistory("controlled final history")

    monkeypatch.setattr(history, "_full", unsupported)
    saved = snapshot(connection)
    with pytest.raises(app.UnsupportedFinalProcessingHistory):
        finalize(connection, h)
    assert snapshot(connection) == saved
