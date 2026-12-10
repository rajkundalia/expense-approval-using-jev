"""Named-retry final authority, separate populations and historical boundaries."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_final_processing import balance, finalize, read
from test_final_processing import connection as _connection_fixture
from test_final_processing import path as _path_fixture
from test_j1_application import captured as captured_j1
from test_j1_application_execution import apply as apply_j1
from test_j1_application_execution import consume
from test_j1_application_recovery import pending_application
from test_j2_application import apply, captured
from test_j2_application_recovery import pending_recovery
from test_revision_context import NOW
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _j2_application_history as history
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval._application_origin import _EXECUTIONS, _FRAMES
from expense_approval.database import connect_database, write_transaction
from expense_approval.evaluation_store import create_evaluation
from expense_approval.revision_context import read_active_revision_context
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings

connection = _connection_fixture
path = _path_fixture


def recovery(c, **changes):
    failed, referral, retry, questions = pending_recovery(c, **changes)
    with write_transaction(c):
        h = apply(c, retry).record
    return h, failed, referral, retry, questions


def pending(c, target, *, kind="J2", identifier=None):
    with write_transaction(c):
        result = admit_semantic_execution(
            c,
            evaluation_id=identifier or str(uuid4()),
            evaluation_run_id="successor",
            target=target,
            question_kind=kind,
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=85),
        )
    assert result.admission is not None
    return result.admission


@pytest.mark.parametrize("deficit", [False, True])
@pytest.mark.parametrize("responses", [0, 1])
def test_recovery_terminal_finances_context_and_reopen(path, deficit, responses):
    with connect_database(path) as c:
        h, _, referral, _, questions = recovery(c, responses=responses)
        if deficit:
            consume(c)
        revisions = snapshot(c)[1]
        r = finalize(c, h).record
        assert r.reason == (
            "FINAL_ALLOWANCE_EXCEEDED" if deficit else "FINAL_CHECKS_PASSED"
        )
        assert r.after.counters == h.after.counters
        assert r.after.anchor.state_version == h.after.anchor.state_version + 1
        assert r.retired_context_event_id == h.issued_context_event_id
        assert r.result_inventory.presence is app.PopulationPresence.ABSENT
        assert r.result_inventory.selection_support is app.SelectionSupport.NOT_REQUIRED
        assert r.source_inventory.target == h.before.anchor
        assert r.authority.current_j1.target_anchor == h.after.anchor
        assert r.authority.saved_j1_evaluation_id == h.assessment.saved_j1_evaluation_id
        assert snapshot(c)[1] == revisions
        saved = snapshot(c)
    with connect_database(path) as c:
        assert read(c, r) == r
        assert app.decode_final_processing(app.encode_final_processing(r)) == r
        assert (
            finalize(c, h, operation_id=r.command.operation_id).kind
            is app.FinalReturnKind.EXACT_REPLAY
        )
        assert finalize(c, h).kind is app.FinalReturnKind.CANONICAL_RETURN
        assert snapshot(c) == saved
        with write_transaction(c):
            lookup = read_active_revision_context(
                c,
                claim_id=h.after.anchor.claim_id,
                context_event_id=h.issued_context_event_id,
            )
            assert lookup.context is None
            for old in [h, referral.record, *(q.record for q in questions)]:
                assert (
                    j2.read_j2_application(c, operation_id=old.command.operation_id)
                    == old
                )
        assert not _FRAMES.get() and not _EXECUTIONS.get()


@pytest.mark.parametrize(
    "kind",
    [
        "pending",
        "failed",
        "legacy",
        "unsupported",
        "success",
        "handoff",
        "state_change",
    ],
)
def test_result_population_displaces_bridge_without_favorable_fallback(
    connection, kind
):
    c = connection
    h, *_ = recovery(c)
    if kind == "legacy":
        with write_transaction(c):
            create_evaluation(
                c,
                evaluation_id="legacy-result",
                claim_id=h.after.anchor.claim_id,
                evidence_version=h.after.anchor.evidence_version,
                evaluation_run_id="legacy",
                question_kind="J2",
                question_revision="legacy",
                model_version="legacy",
                expected_status=h.after.anchor.status,
                expected_state_version=h.after.anchor.state_version,
                started_at=NOW + timedelta(seconds=85),
                input_snapshot_json="{}",
            )
    elif kind in ("success", "handoff", "state_change"):
        source = captured(
            c,
            claim_id=h.after.anchor.claim_id,
            seconds=85,
            label="UNCLEAR" if kind == "state_change" else "SUPPORTED",
        )
        if kind != "success":
            with write_transaction(c):
                successor = apply(c, source).record
    else:
        source = pending(c, h.after.anchor)
        if kind in ("failed", "unsupported"):
            with write_transaction(c):
                capture_semantic_completion(
                    c,
                    evaluation_id=source.evaluation_id,
                    claim_id=h.after.anchor.claim_id,
                    completed_at=NOW + timedelta(seconds=86),
                    response_json=None,
                    failure_code="TIMEOUT",
                )
                if kind == "unsupported":
                    with corruption(c):
                        c.execute(
                            "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id=?",
                            (
                                '{"format":"execution-capture","version":999}',
                                source.evaluation_id,
                            ),
                        )
    r = finalize(c, h).record
    if kind == "state_change":
        assert r.reason == "CURRENT_ANCHOR_CHANGED"
        assert r.result_inventory is None
    else:
        assert r.reason == "RESULT_ANCHOR_ATTEMPT_PRESENT"
        assert r.result_inventory.presence is app.PopulationPresence.PRESENT
        assert r.result_inventory.selected_evaluation_id is None
        assert r.result_inventory.selection_support is app.SelectionSupport.NOT_REQUIRED
        assert r.authority is None
    assert balance(c) == 0
    assert read(c, r) == r
    if kind == "handoff":
        accepted = finalize(c, successor).record
        assert accepted.outcome is app.FinalOutcome.PROCESSABLE
        assert accepted.result_inventory is None  # ancestral bridge is historical
        assert read(c, accepted) == accepted


def test_source_reselection_is_separate_from_result_population(connection):
    c = connection
    h, *_ = recovery(c)
    # A later/backdated insertion at the historical source is observable now;
    # it does not rewrite the original handoff's saved selection.
    with write_transaction(c):
        c.execute(
            """INSERT INTO evaluations(evaluation_id,claim_id,evidence_version,evaluation_run_id,
            question_kind,question_revision,model_version,expected_status,expected_state_version,
            started_at,input_snapshot_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "source-later",
                h.before.anchor.claim_id,
                h.before.anchor.evidence_version,
                "late-source",
                "J2",
                "legacy",
                "legacy",
                h.before.anchor.status,
                h.before.anchor.state_version,
                (NOW + timedelta(seconds=90)).isoformat(),
                "{}",
            ),
        )
    pending(c, h.after.anchor)
    r = finalize(c, h).record
    assert r.reason == "SOURCE_J2_SELECTION_CHANGED"
    assert r.source_inventory.selected_evaluation_id == "source-later"
    assert r.result_inventory is r.authority is None
    assert read(c, r) == r
    # A fresh successor renews its own source. The ancestor's now-superseded
    # source selection remains historical and is not renewed recursively.
    successor_source = captured(
        c, claim_id=h.after.anchor.claim_id, label="SUPPORTED", seconds=91
    )
    with write_transaction(c):
        successor = apply(c, successor_source).record
    terminal = finalize(c, successor).record
    assert terminal.outcome is app.FinalOutcome.PROCESSABLE
    assert terminal.result_inventory is None
    assert read(c, r) == r
    assert read(c, terminal) == terminal


@pytest.mark.parametrize("positive", [False, True])
def test_unsupported_result_inventory_is_never_absence(
    connection, monkeypatch, positive
):
    c = connection
    h, *_ = recovery(c)
    member = pending(c, h.after.anchor)
    original_membership = history._candidate_membership
    original_candidate = history._candidate

    def unavailable_membership(c, row, target):
        if target == h.after.anchor:
            raise j2.UnsupportedJ2ApplicationHistory("Membership unavailable")
        return original_membership(c, row, target)

    def unavailable_order(c, row):
        if row["evaluation_id"] == member.evaluation_id:
            raise j2.UnsupportedJ2ApplicationHistory("Ordering unavailable")
        return original_candidate(c, row)

    with monkeypatch.context() as patch:
        patch.setattr(
            history,
            "_candidate" if positive else "_candidate_membership",
            unavailable_order if positive else unavailable_membership,
        )
        r = finalize(c, h).record
    assert r.reason == (
        "RESULT_ANCHOR_ATTEMPT_PRESENT"
        if positive
        else "CANDIDATE_ARBITRATION_UNSUPPORTED"
    )
    assert r.result_inventory.completeness is j2.ObservationSupport.UNSUPPORTED
    assert r.result_inventory.selected_evaluation_id is None
    assert r.result_inventory.member_evaluation_ids == (
        (member.evaluation_id,) if positive else ()
    )
    assert r.authority is None
    assert read(c, r) == r


@pytest.mark.parametrize("unsupported_first", [False, True])
def test_result_scan_integrity_precedes_presence_and_unsupported(
    connection, monkeypatch, unsupported_first
):
    c = connection
    h, *_ = recovery(c)
    opaque = pending(c, h.after.anchor)
    bad = pending(c, h.after.anchor)
    with write_transaction(c), corruption(c):
        c.execute(
            "UPDATE semantic_execution_admissions SET selected_j1_evaluation_id=NULL WHERE evaluation_id=?",
            (bad.evaluation_id,),
        )
    original_rows, original_membership = (
        history._candidate_rows,
        history._candidate_membership,
    )

    def rows(c, target):
        values = original_rows(c, target)
        return sorted(
            values,
            key=lambda row: (row["evaluation_id"] == opaque.evaluation_id)
            != unsupported_first,
        )

    def membership(c, row, target):
        if row["evaluation_id"] == opaque.evaluation_id:
            raise j2.UnsupportedJ2ApplicationHistory("Opaque sibling")
        return original_membership(c, row, target)

    monkeypatch.setattr(history, "_candidate_rows", rows)
    monkeypatch.setattr(history, "_candidate_membership", membership)
    before = snapshot(c)
    with pytest.raises(j2.MalformedJ2ApplicationHistory):
        finalize(c, h)
    assert snapshot(c) == before


@pytest.mark.parametrize("changed", ["threshold", "j1_pending", "j1_matching"])
def test_recovery_renews_thresholds_and_exact_j1_at_result(connection, changed):
    c = connection
    h, *_ = recovery(c)
    if changed == "j1_pending":
        pending(c, h.after.anchor, kind="J1")
    elif changed == "j1_matching":
        captured_j1(
            c,
            existing_claim_id=h.after.anchor.claim_id,
            admitted_at=NOW + timedelta(seconds=85),
        )
    r = finalize(
        c,
        h,
        settings=Settings(jev_min_confidence=0.8)
        if changed == "threshold"
        else Settings(),
    ).record
    assert r.reason == (
        "THRESHOLDS_CHANGED" if changed == "threshold" else "J1_SELECTION_CHANGED"
    )
    assert r.result_inventory.presence is app.PopulationPresence.ABSENT
    assert r.financial.support is j2.ObservationSupport.NOT_ASSESSED
    assert read(c, r) == r


@pytest.mark.parametrize(
    "damage", ["witness", "opaque_witness", "predecessor", "counter", "result_state"]
)
def test_bridge_contradictions_roll_back_before_processing(connection, damage):
    c = connection
    h, _, referral, retry, _ = recovery(c)
    with write_transaction(c), corruption(c):
        if damage in ("witness", "opaque_witness"):
            c.execute(
                "UPDATE semantic_execution_admissions SET retry_evaluation_id=? WHERE evaluation_id=?",
                (retry.selected_j1_evaluation_id, retry.evaluation_id),
            )
            if damage == "opaque_witness":
                c.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                    (
                        '{"format":"execution-admission","version":999}',
                        retry.evaluation_id,
                    ),
                )
        elif damage == "predecessor":
            c.execute(
                "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                (retry.evaluation_id, referral.record.issued_context_event_id),
            )
        else:
            value = json.loads(j2.encode_j2_application(h))
            fields = value["record"]["fields"]
            if damage == "counter":
                fields["after"]["fields"]["counters"]["fields"][
                    "semantic_responses"
                ] += 1
            else:
                fields["after"]["fields"]["anchor"]["fields"]["state_version"] += 1
            c.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(value), h.command.operation_id),
            )
    before = snapshot(c)
    with pytest.raises(ValueError) as caught:
        finalize(c, h)
    assert not isinstance(
        caught.value,
        (app.UnsupportedFinalProcessingHistory, j2.UnsupportedJ2ApplicationHistory),
    )
    assert snapshot(c) == before


@pytest.mark.parametrize(
    "damage", ["missing", "wrong_target", "fake_winner", "wrong_reason"]
)
def test_recovery_receipt_rejects_impossible_result_observations(connection, damage):
    h, *_ = recovery(connection)
    r = finalize(connection, h).record
    if damage == "missing":
        changes = {"result_inventory": None}
    elif damage == "wrong_target":
        changes = {
            "result_inventory": replace(r.result_inventory, target=h.before.anchor)
        }
    elif damage == "fake_winner":
        with pytest.raises(ValueError):
            replace(r.result_inventory, selected_evaluation_id=h.command.evaluation_id)
        return
    else:
        changes = {
            "outcome": app.FinalOutcome.SUPERSEDED,
            "reason": "RESULT_ANCHOR_ATTEMPT_PRESENT",
        }
    with pytest.raises(ValueError):
        replace(r, **changes)
    encoded = json.loads(app.encode_final_processing(r))
    if damage == "missing":
        del encoded["record"]["fields"]["result_inventory"]
        with pytest.raises(app.MalformedFinalProcessingHistory):
            app.decode_final_processing(json.dumps(encoded))


def test_mixed_j1_then_j2_recovery_finality_preserves_historical_proofs(connection):
    c = connection
    j1 = pending_application(c, "recovery")
    with write_transaction(c):
        first = apply_j1(c, j1, occurred_at=NOW + timedelta(seconds=40)).record
    claim_id = j1.assessment.target_anchor.claim_id
    failed = captured(c, claim_id=claim_id, failure="TIMEOUT", seconds=50)
    with write_transaction(c):
        apply(c, failed)
    retry = captured(
        c, claim_id=claim_id, retry=failed.evaluation_id, label="SUPPORTED", seconds=70
    )
    with write_transaction(c):
        h = apply(c, retry).record
    r = finalize(c, h).record
    assert r.outcome is app.FinalOutcome.PROCESSABLE
    assert read(c, r) == r
    from expense_approval.j1_application import read_j1_application

    with write_transaction(c):
        assert read_j1_application(c, operation_id=first.command.operation_id) == first
        assert j2.read_j2_application(c, operation_id=h.command.operation_id) == h
    assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_positive_result_sibling_displaces_despite_unproven_membership(
    connection, monkeypatch
):
    c = connection
    h, *_ = recovery(c)
    opaque = pending(c, h.after.anchor)
    known = pending(c, h.after.anchor)
    original = history._candidate_membership

    def membership(c, row, target):
        if row["evaluation_id"] == opaque.evaluation_id:
            raise j2.UnsupportedJ2ApplicationHistory("Unproven sibling")
        return original(c, row, target)

    with monkeypatch.context() as patch:
        patch.setattr(history, "_candidate_membership", membership)
        r = finalize(c, h).record
    assert r.reason == "RESULT_ANCHOR_ATTEMPT_PRESENT"
    assert r.result_inventory.member_evaluation_ids == (known.evaluation_id,)
    assert r.result_inventory.completeness is j2.ObservationSupport.UNSUPPORTED
    assert read(c, r) == r
