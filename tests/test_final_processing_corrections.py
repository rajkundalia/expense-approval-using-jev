"""Independent-review regressions for the four Slice 1 findings."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_final_processing import connection as _connection_fixture
from test_final_processing import finalize, handoff, read
from test_final_processing import path as _path_fixture
from test_revision_context import NOW
from test_semantic_prerequisite_reader import snapshot

from expense_approval import _final_processing_authority as authority
from expense_approval import _final_processing_history as history
from expense_approval import final_processing as app
from expense_approval import j2_application as j2
from expense_approval.database import write_transaction
from expense_approval.revision_context import CONTEXT_ESTABLISHED
from expense_approval.settings import Settings

connection = _connection_fixture
path = _path_fixture


@pytest.mark.parametrize("version", [1, 99])
@pytest.mark.parametrize("operation", ["new", "replay", "read"])
def test_f1_wrong_kind_final_receipt_never_escapes_discovery(
    connection, version, operation
):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = version
        connection.execute(
            "UPDATE claim_events SET event_kind='OTHER',details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
    saved = snapshot(connection)
    with pytest.raises(app.MalformedFinalProcessingHistory):
        if operation == "read":
            read(connection, r)
        elif operation == "replay":
            finalize(connection, h, operation_id=r.command.operation_id)
        else:
            finalize(connection, h)
    assert snapshot(connection) == saved


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "contradiction", ["outer_status", "inner_owner", "inner_revision"]
)
def test_f2_opaque_successor_cannot_hide_later_flat_contradiction(
    connection, reverse, contradiction
):
    h = handoff(connection)
    r = finalize(connection, h).record
    valid = dict(
        claim_id=h.after.anchor.claim_id,
        revision_id=r.after.anchor.revision_id,
        evidence_version=r.after.anchor.evidence_version,
        status=r.after.anchor.status,
        state_version=r.after.anchor.state_version,
    )
    entries = [
        (valid.copy(), r.after.anchor.status),
        (valid.copy(), r.after.anchor.status),
    ]
    if contradiction == "outer_status":
        entries[1] = (entries[1][0], "HUMAN_REVIEW")
    elif contradiction == "inner_owner":
        entries[1][0]["claim_id"] = "wrong-owner"
    else:
        entries[1][0]["revision_id"] = "wrong-revision"
    if reverse:
        entries.reverse()
    with write_transaction(connection):
        for coordinates, status in entries:
            body = {
                "context_after": {
                    "format": "revision-admission-context",
                    "version": 99,
                    "anchor": coordinates,
                }
            }
            connection.execute(
                "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,evidence_version,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid4()),
                    valid["claim_id"],
                    (NOW + timedelta(seconds=101)).isoformat(),
                    CONTEXT_ESTABLISHED,
                    valid["revision_id"],
                    valid["evidence_version"],
                    valid["status"],
                    status,
                    json.dumps(body),
                ),
            )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        read(connection, r)


def test_related_opaque_nested_handoff_does_not_hide_owner_contradiction(connection):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        fields = body["record"]["fields"]["handoff"]["fields"]
        fields["command"]["fields"]["target"]["fields"]["claim_id"] = "wrong-owner"
        fields["issued_question"] = {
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
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)


@pytest.mark.parametrize(
    "reason",
    [
        "THRESHOLDS_CHANGED",
        "J1_PREREQUISITE_UNSUPPORTED",
        "J1_SELECTION_CHANGED",
        "J1_PREREQUISITE_NOT_SATISFIED",
        "CURRENT_EVIDENCE_UNSUPPORTED",
        "CONTEXT_UNPROVEN",
        "EMPLOYEE_ACTION_REQUIRED",
        "NO_PROCESSING_AUTHORITY",
    ],
)
def test_f3_authority_blocker_cannot_omit_reached_assessment(connection, reason):
    h = handoff(connection)
    r = finalize(connection, h, settings=Settings(jev_min_confidence=0.8)).record
    with pytest.raises(ValueError):
        replace(r, reason=reason, authority=None)
    body = json.loads(app.encode_final_processing(r))
    body["record"]["fields"]["reason"] = reason
    body["record"]["fields"]["authority"] = None
    with pytest.raises(app.MalformedFinalProcessingHistory):
        app.decode_final_processing(json.dumps(body))


@pytest.mark.parametrize(
    "reason",
    [
        "J1_PREREQUISITE_UNSUPPORTED",
        "J1_SELECTION_CHANGED",
        "J1_PREREQUISITE_NOT_SATISFIED",
    ],
)
def test_f3_j1_blocker_requires_corresponding_renewed_resolution(reason):
    with pytest.raises(ValueError):
        app.FinalAuthorityAssessment(
            j2.ObservationSupport.UNSUPPORTED, reason, "admission", "j1", None
        )


@pytest.mark.parametrize(
    "blocker", ["CURRENT_EVIDENCE_UNSUPPORTED", "CONTEXT_UNPROVEN"]
)
def test_f4_local_authority_precedes_source_arbitration(
    connection, monkeypatch, blocker
):
    h = handoff(connection)
    original = authority._read_prerequisite_snapshot

    def local(c, **kwargs):
        facts = original(c, **kwargs)
        if blocker == "CURRENT_EVIDENCE_UNSUPPORTED":
            return replace(facts, admission=None)
        if blocker == "CONTEXT_UNPROVEN":
            return replace(facts, context_reason="unproven")
        raise AssertionError(blocker)

    monkeypatch.setattr(authority, "_read_prerequisite_snapshot", local)

    def forbidden(*a, **k):
        pytest.fail("Source arbitration ran before current authority blocker")

    monkeypatch.setattr(authority, "_discover_candidates", forbidden)
    result = finalize(connection, h)
    assert result.record.reason == blocker
    assert result.record.source_inventory is None


@pytest.mark.parametrize(
    "reason",
    [
        "J1_PREREQUISITE_UNSUPPORTED",
        "J1_SELECTION_CHANGED",
        "J1_PREREQUISITE_NOT_SATISFIED",
    ],
)
def test_f3_j1_reason_rejects_a_resolved_matching_j1(connection, reason):
    h = handoff(connection)
    resolution = h.assessment.current_j1
    with pytest.raises(ValueError):
        app.FinalAuthorityAssessment(
            j2.ObservationSupport.UNSUPPORTED,
            reason,
            h.assessment.evidence_admission_event_id,
            h.assessment.saved_j1_evaluation_id,
            resolution,
        )
    r = finalize(connection, h, settings=Settings(jev_min_confidence=0.8)).record
    from expense_approval._final_processing_codec import _encode

    body = json.loads(app.encode_final_processing(r))
    fields = body["record"]["fields"]
    fields["reason"] = reason
    fields["authority"]["fields"]["blocker"] = reason
    fields["authority"]["fields"]["current_j1"] = _encode(resolution)
    with pytest.raises(app.MalformedFinalProcessingHistory):
        app.decode_final_processing(json.dumps(body))


@pytest.mark.parametrize(
    "mutation", ["selection", "context", "j1", "duplicate", "recovery"]
)
def test_f3_threshold_blocker_rejects_impossible_stage_observations(
    connection, mutation
):
    h = handoff(connection)
    r = finalize(connection, h, settings=Settings(jev_min_confidence=0.8)).record
    changes = {
        "selection": {"source_inventory": None},
        "context": {
            "context_before": j2.ContextObservation(j2.ObservationSupport.NOT_ASSESSED),
            "context_after": j2.ContextObservation(j2.ObservationSupport.NOT_ASSESSED),
        },
        "duplicate": {"duplicate_support": j2.ObservationSupport.SUPPORTED},
        "recovery": {
            "reason": "RECOVERY_NOT_ENABLED",
            "authority": None,
            "source_inventory": None,
        },
    }
    if mutation == "j1":
        with pytest.raises(ValueError):
            replace(r.authority, current_j1=h.assessment.current_j1)
    else:
        with pytest.raises(ValueError):
            replace(r, **changes[mutation])


def test_f3_unsupported_arbitration_has_no_semantic_assessment(connection, monkeypatch):
    h = handoff(connection)

    def opaque(*a, **k):
        raise j2.UnsupportedJ2ApplicationHistory("opaque membership")

    monkeypatch.setattr(authority, "_discover_candidates", opaque)
    r = finalize(connection, h).record
    with pytest.raises(ValueError):
        replace(r, source_inventory=None)
    body = json.loads(app.encode_final_processing(r))
    body["record"]["fields"]["source_inventory"] = None
    with pytest.raises(app.MalformedFinalProcessingHistory):
        app.decode_final_processing(json.dumps(body))


def test_f4_order_is_local_then_arbitration_then_semantics_then_finance(
    connection, monkeypatch
):
    from expense_approval import _final_processing_store as store

    h = handoff(connection)
    calls = []
    for name in (
        "_current_authority",
        "_source_inventory",
        "_assess",
        "_blocking_owner",
        "_observe_financial",
    ):
        original = getattr(store, name)

        def logged(*a, _name=name, _original=original, **k):
            calls.append(_name)
            return _original(*a, **k)

        monkeypatch.setattr(store, name, logged)
    assert finalize(connection, h).record.outcome is app.FinalOutcome.PROCESSABLE
    assert calls == [
        "_current_authority",
        "_source_inventory",
        "_assess",
        "_blocking_owner",
        "_observe_financial",
    ]


@pytest.mark.parametrize("coherent", [False, True])
def test_related_early_evidence_snapshot_does_not_authorize_unknown_semantics(
    connection,
    coherent,
):
    h = handoff(connection)
    with write_transaction(connection), corruption(connection):
        row = connection.execute(
            "SELECT raw_evidence_json FROM claim_revisions WHERE revision_id=?",
            (h.after.anchor.revision_id,),
        ).fetchone()
        body = json.loads(row[0])
        body["version"] = 99
        connection.execute(
            "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
            (json.dumps(body), h.after.anchor.revision_id),
        )
        if coherent:
            event = connection.execute(
                "SELECT event_id,details_json FROM claim_events WHERE claim_id=? AND event_kind='INITIAL_CLAIM_ADMITTED'",
                (h.after.anchor.claim_id,),
            ).fetchone()
            receipt = json.loads(event[1])
            receipt["request"]["raw_evidence_json"] = json.dumps(body)
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(receipt), event[0]),
            )
    with write_transaction(connection):
        evidence = history._evidence(connection, h.after.anchor)
        command = app.FinalProcessingCommand.from_settings(
            operation_id=str(uuid4()),
            handoff_operation_id=h.command.operation_id,
            target=h.after.anchor,
            settings=Settings(),
            occurred_at=NOW + timedelta(seconds=100),
        )
        # Isolate the supported historical-source premise from this current-only check.
        assert evidence.requested_reimbursement > 0
        if coherent:
            assessment, _, _ = authority._current_authority(connection, command, h)
            assert assessment.blocker == "CURRENT_EVIDENCE_UNSUPPORTED"
        else:
            from expense_approval.semantic_prerequisites import (
                MalformedSemanticPrerequisiteHistory,
            )

            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                authority._current_authority(connection, command, h)


@pytest.mark.parametrize("version", [1, 99])
def test_f1_wrong_kind_audit_receipt_cannot_allow_new_processing(connection, version):
    h = handoff(connection)
    r = finalize(connection, h, settings=Settings(jev_min_confidence=0.8)).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = version
        connection.execute(
            "UPDATE claim_events SET event_kind='OTHER',details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)


def test_f1_genuine_other_event_collision_remains_operation_conflict(connection):
    h = handoff(connection)
    with pytest.raises(app.FinalProcessingConflict):
        finalize(connection, h, operation_id=h.command.operation_id)


@pytest.mark.parametrize(
    "damage", ["before_status", "after_status", "j1_target", "saved_j1"]
)
def test_related_opaque_final_keeps_independent_observation_associations(
    connection, damage
):
    h = handoff(connection)
    other = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = 99
        fields = body["record"]["fields"]
        if damage in ("before_status", "after_status"):
            fields[damage.split("_")[0]]["fields"]["anchor"]["fields"]["status"] = (
                "HUMAN_REVIEW"
            )
        elif damage == "j1_target":
            fields["authority"]["fields"]["current_j1"]["fields"]["target_anchor"][
                "fields"
            ]["claim_id"] = "wrong-owner"
        else:
            fields["authority"]["fields"]["saved_j1_evaluation_id"] = (
                other.assessment.saved_j1_evaluation_id
            )
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)


def test_f2_opaque_final_envelope_cannot_hide_context_owner_contradiction(connection):
    h = handoff(connection)
    r = finalize(connection, h).record
    with write_transaction(connection), corruption(connection):
        body = json.loads(app.encode_final_processing(r))
        body["version"] = 99
        connection.execute(
            "UPDATE claim_events SET details_json=? WHERE event_id=?",
            (json.dumps(body), r.command.operation_id),
        )
        context = {
            "context_after": {
                "format": "revision-admission-context",
                "version": 99,
                "anchor": {
                    "claim_id": "wrong-owner",
                    "state_version": r.after.anchor.state_version,
                },
            }
        }
        connection.execute(
            "INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,revision_id,evidence_version,to_status,details_json) VALUES(?,?,?,?,?,?,?,?)",
            (
                str(uuid4()),
                h.after.anchor.claim_id,
                (NOW + timedelta(seconds=101)).isoformat(),
                CONTEXT_ESTABLISHED,
                r.after.anchor.revision_id,
                r.after.anchor.evidence_version,
                r.after.anchor.status,
                json.dumps(context),
            ),
        )
    with pytest.raises(app.MalformedFinalProcessingHistory):
        finalize(connection, h)
