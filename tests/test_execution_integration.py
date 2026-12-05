"""Compatibility across an explicit upgrade and committed production boundaries."""

from datetime import timedelta
from pathlib import Path

import pytest
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import anchor, snapshot
from test_semantic_prerequisite_retry import response

import expense_approval.database as database
from expense_approval.database import (
    UnsupportedDatabaseSchema,
    connect_database,
    upgrade_database,
    write_transaction,
)
from expense_approval.evaluation_store import (
    complete_evaluation,
    create_evaluation,
    get_evaluation,
)
from expense_approval.initial_admission import admit_initial_claim
from expense_approval.semantic_execution import (
    ExecutionAdmissionBlocker,
    ExecutionAdmissionOutcome,
    ExecutionProvenanceStatus,
    admit_semantic_execution,
    capture_semantic_completion,
    read_execution_provenance,
)
from expense_approval.semantic_requests import build_semantic_request
from expense_approval.settings import Settings


def test_upgraded_v1_claim_supports_committed_j1_j2_and_durable_replay(tmp_path):
    path = tmp_path / "upgraded-execution.sqlite3"
    # Use frozen repository-generated v1 DDL, then only production business APIs.
    with connect_database(path) as c, write_transaction(c):
        database._execute_schema(
            c,
            Path(database.__file__)
            .with_name("schema_v1.sql")
            .read_text(encoding="utf-8"),
        )
        c.execute("PRAGMA user_version=1")
        initial = admit_initial_claim(
            c,
            operation_id="11111111-1111-4111-8111-111111111111",
            raw_input=payload(),
            submitted_at=NOW,
        )
        request = build_semantic_request(
            c, claim_id=initial.claim_id, question_kind="J1"
        )
        create_evaluation(
            c,
            evaluation_id="legacy-j1",
            claim_id=initial.claim_id,
            evidence_version=request.anchor.evidence_version,
            evaluation_run_id="legacy-run",
            question_kind="J1",
            question_revision=request.question_revision,
            model_version=request.model_version,
            expected_status=request.anchor.status,
            expected_state_version=request.anchor.state_version,
            started_at=NOW,
            input_snapshot_json=request.input_snapshot_json,
        )
        legacy_completion = dict(
            evaluation_id="legacy-j1",
            claim_id=initial.claim_id,
            completed_at=NOW + timedelta(seconds=1),
            response_json=response(request),
            failure_code=None,
        )
        complete_evaluation(c, **legacy_completion)
        original = snapshot(c)
        target = request.anchor
        j1_command = dict(
            evaluation_id="new-j1",
            evaluation_run_id="run",
            target=target,
            question_kind="J1",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=10),
        )
        with pytest.raises(UnsupportedDatabaseSchema):
            admit_semantic_execution(c, **j1_command)
        assert snapshot(c) == original

    upgrade_database(path)
    with connect_database(path) as c, write_transaction(c):
        assert database.validate_schema(c) == 2 and snapshot(c) == original
        assert (
            read_execution_provenance(c, evaluation_id="legacy-j1").status
            is ExecutionProvenanceStatus.ABSENT
        )
        assert dict(complete_evaluation(c, **legacy_completion)) == dict(
            get_evaluation(c, "legacy-j1")
        )
        # A migrated legacy result retains descriptive value, without promotion
        # into the additional execution gate's selected-J1 authority.
        blocked = admit_semantic_execution(
            c, **dict(j1_command, evaluation_id="blocked-j2", question_kind="J2")
        )
        assert blocked.outcome is ExecutionAdmissionOutcome.BLOCKED
        assert (
            blocked.blocker
            is ExecutionAdmissionBlocker.J1_EXECUTION_PROVENANCE_UNPROVEN
        )
        assert blocked.assessment.historical_j1.selected_evaluation_id == "legacy-j1"
        assert snapshot(c) == original

    # Reopen for each boundary: no provider-spanning transaction is simulated.
    with connect_database(path) as c, write_transaction(c):
        j1 = admit_semantic_execution(c, **j1_command)
        assert j1.outcome is ExecutionAdmissionOutcome.ADMITTED
    j1_completion = dict(
        evaluation_id="new-j1",
        claim_id=initial.claim_id,
        completed_at=NOW + timedelta(seconds=11),
        response_json=response(j1.admission.assessment.request),
        failure_code=None,
    )
    with connect_database(path) as c, write_transaction(c):
        first_capture = capture_semantic_completion(c, **j1_completion)
    j2_command = dict(
        j1_command,
        evaluation_id="new-j2",
        question_kind="J2",
        admitted_at=NOW + timedelta(seconds=20),
    )
    with connect_database(path) as c, write_transaction(c):
        j2 = admit_semantic_execution(c, **j2_command)
        assert j2.outcome is ExecutionAdmissionOutcome.ADMITTED
        assert j2.admission.selected_j1_evaluation_id == "new-j1"
        assert j2.assessment.historical_j1.selected_evaluation_id == "new-j1"
    j2_completion = dict(
        evaluation_id="new-j2",
        claim_id=initial.claim_id,
        completed_at=NOW + timedelta(seconds=21),
        response_json=response(j2.admission.assessment.request),
        failure_code=None,
    )
    with connect_database(path) as c, write_transaction(c):
        second_capture = capture_semantic_completion(c, **j2_completion)
        assert second_capture.capture.observed_anchor == target
        assert second_capture.capture.disposition is None

    with connect_database(path) as c, write_transaction(c):
        before = c.total_changes
        for admission_command, completion_command, admitted, captured in (
            (j1_command, j1_completion, j1, first_capture),
            (j2_command, j2_completion, j2, second_capture),
        ):
            replay = admit_semantic_execution(c, **admission_command)
            assert replay.replayed and replay.admission == admitted.admission
            replay_capture = capture_semantic_completion(c, **completion_command)
            assert (
                replay_capture.replayed and replay_capture.capture == captured.capture
            )
            history = read_execution_provenance(
                c, evaluation_id=admission_command["evaluation_id"]
            )
            assert history.status is ExecutionProvenanceStatus.CAPTURED
            assert (
                history.admission == admitted.admission
                and history.capture == captured.capture
            )
        assert c.total_changes == before
        assert snapshot(c)[:3] == original[:3]
        assert tuple(get_evaluation(c, "legacy-j1")) == original[3][0]
        assert anchor(c, initial.claim_id) == target
        assert (
            c.execute("SELECT count(*) FROM semantic_execution_admissions").fetchone()[
                0
            ]
            == 2
        )
        assert (
            c.execute("SELECT count(*) FROM semantic_execution_captures").fetchone()[0]
            == 2
        )
