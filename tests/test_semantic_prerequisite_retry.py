"""Named technical-failure witnesses are not orchestration decisions."""

import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from test_historical_j1_reader import record
from test_revision_admission_execution import attempt, no_action_seed
from test_revision_context import NOW, insert_context_event, open_context, payload, seed
from test_semantic_prerequisite_reader import admit, anchor, change_event, snapshot

import expense_approval._semantic_prerequisite_retry as retry
from expense_approval._semantic_prerequisite_eligibility import _assess_eligibility
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_context import ContextMode
from expense_approval.semantic_prerequisites import MalformedSemanticPrerequisiteHistory
from expense_approval.semantic_prerequisites import PrerequisiteReason as Reason
from expense_approval.semantic_requests import build_semantic_request
from expense_approval.settings import Settings


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "retry.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def request(connection, result, kind="J1"):
    return build_semantic_request(
        connection, claim_id=result.claim_id, question_kind=kind
    )


def failed(connection, material, **changes):
    values = dict(
        question_kind=material.question_kind,
        completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        error_json='{"code":"TIMEOUT"}',
    )
    values.update(changes)
    return record(connection, material, **values)


def response(material, *, reliable=True):
    labels = tuple(dict(material.criteria))
    body = {
        "model": material.model_version,
        "answers": {
            material.question_name: {
                "type": "choice",
                "choice": labels[0],
                "confidence": 0.7 if reliable else 0.69,
                "probabilities": {
                    label: 0.65 if index == 0 else 0.35 if index == 1 else 0
                    for index, label in enumerate(labels)
                },
            }
        },
    }
    return json.dumps(body)


def check(connection, material, evaluation_id, **changes):
    values = dict(
        target=anchor(connection, material.anchor.claim_id),
        question_kind=material.question_kind,
        settings=Settings(),
        retry_evaluation_id=evaluation_id,
    )
    values.update(changes)
    return _assess_eligibility(connection, **values)


def failure_context(
    connection, material, evaluation_id, *, linked=True, status="HUMAN_REVIEW"
):
    context = open_context(
        claim=material.anchor.claim_id,
        revision=material.anchor.revision_id,
        event="failure-context",
    )
    context = replace(
        context,
        mode=ContextMode.NO_EMPLOYEE_ACTION,
        obligation=None,
        state=replace(
            context.state,
            anchor=replace(context.state.anchor, status=status),
            reason_code="TECHNICAL_FAILURE",
        ),
    )
    connection.execute(
        "UPDATE claims SET status=?,reason_code='TECHNICAL_FAILURE',state_version=2 WHERE claim_id=?",
        (status, material.anchor.claim_id),
    )
    insert_context_event(connection, "failure-context", context)
    if linked:
        connection.execute("DROP TRIGGER IF EXISTS events_no_update")
        connection.execute(
            "UPDATE claim_events SET evaluation_id=? WHERE event_id='failure-context'",
            (evaluation_id,),
        )
    return context


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_recorded_technical_failure_same_state_is_eligible_privately(connection, kind):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        identifier = failed(connection, material)
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        assert facts.local_checks_passed
        assert facts.retry.source_anchor == material.anchor
        assert (
            facts.retry.failure_kind == "RECORDED_FAILURE"
            and facts.retry.failure_reason == "TIMEOUT"
        )
        assert snapshot(connection) == before


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize(
    "content,expected_kind,expected_reason",
    [
        (" ", "MISSING", "MISSING_RESPONSE"),
        ("{}", "INVALID", "MISSING_FIELD"),
        ('{"a":1,"a":2}', "INVALID", "DUPLICATE_KEY"),
        ("model-mismatch", "UNSUPPORTED", "MODEL_MISMATCH"),
    ],
)
def test_existing_interpreter_technical_content_classifications_are_preserved(
    connection, kind, content, expected_kind, expected_reason
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        if content == "model-mismatch":
            content = response(material).replace(
                material.model_version, "different-model"
            )
        connection.execute("PRAGMA ignore_check_constraints=ON")
        identifier = failed(
            connection, material, error_json=None, response_json=content
        )
        connection.execute("PRAGMA ignore_check_constraints=OFF")
        facts = check(connection, material, identifier)
        assert facts.local_checks_passed
        assert (facts.retry.failure_kind, facts.retry.failure_reason) == (
            expected_kind,
            expected_reason,
        )


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize("reliable", [False, True])
def test_valid_semantic_response_is_not_a_technical_failure_even_if_unreliable(
    connection, kind, reliable
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        identifier = failed(
            connection,
            material,
            error_json=None,
            response_json=response(material, reliable=reliable),
        )
        assert (
            check(connection, material, identifier).reason
            is Reason.RETRY_NOT_TECHNICAL_FAILURE
        )


@pytest.mark.parametrize(
    "case,expected",
    [
        ("missing", Reason.RETRY_WITNESS_NOT_FOUND),
        ("pending", Reason.RETRY_NOT_TECHNICAL_FAILURE),
        ("pending-unknown", Reason.RETRY_NOT_TECHNICAL_FAILURE),
        ("stale", Reason.RETRY_STALE),
        ("diagnostic", Reason.RETRY_ROLE_INELIGIBLE),
        ("terminal-source", Reason.RETRY_ROLE_INELIGIBLE),
        ("future-state", Reason.RETRY_TARGET_MISMATCH),
        ("other-kind", Reason.RETRY_TARGET_MISMATCH),
    ],
)
def test_named_witness_conclusive_classifications(connection, case, expected):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        if case == "missing":
            identifier = "absent"
        elif case.startswith("pending"):
            identifier = record(
                connection,
                material,
                input_snapshot_json='{"format":"future"}'
                if case == "pending-unknown"
                else material.input_snapshot_json,
            )
        elif case == "terminal-source":
            identifier = failed(
                connection,
                replace(
                    material, anchor=replace(material.anchor, status="PROCESSABLE")
                ),
            )
        elif case == "other-kind":
            identifier = failed(
                connection, material, question_kind="J2", input_snapshot_json="{}"
            )
        elif case == "future-state":
            identifier = failed(connection, material, expected_state_version=2)
        else:
            identifier = failed(
                connection,
                material,
                write_disposition="STALE" if case == "stale" else "DIAGNOSTIC",
            )
        assert check(connection, material, identifier).reason is expected


def test_unrelated_named_claim_is_a_mismatch_without_inspecting_foreign_payload(
    connection,
):
    result = admit(connection)
    other = admit(connection, invoice_number="other")
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(
            connection,
            request(connection, other),
            input_snapshot_json="{}",
            started_at="malformed-foreign-time",
        )
        assert (
            check(connection, material, identifier).reason
            is Reason.RETRY_TARGET_MISMATCH
        )


def test_retry_from_previous_accepted_revision_is_not_current_retry_evidence(
    connection,
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        material = build_semantic_request(
            connection, claim_id=context.state.anchor.claim_id, question_kind="J1"
        )
        identifier = failed(connection, material)
        result = attempt(connection, event, context)
        assert (
            check(connection, material, identifier).reason
            is Reason.RETRY_TARGET_MISMATCH
        )
        assert anchor(connection, result.claim_id).evidence_version == 2


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize(
    "profile", ["model", "revision", "unsupported-format", "unsupported-version"]
)
def test_known_incompatible_and_unknown_profiles_are_distinct(
    connection, kind, profile
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        value = json.loads(material.input_snapshot_json)
        changes = {}
        if profile == "model":
            value["request"]["model"] = changes["model_version"] = "old-model"
        elif profile == "revision":
            value["question_revision"] = changes["question_revision"] = "old-revision"
        elif profile == "unsupported-format":
            value = {"format": "future"}
        else:
            value["version"] = 99
        identifier = failed(
            connection, material, input_snapshot_json=json.dumps(value), **changes
        )
        expected = (
            Reason.RETRY_SNAPSHOT_UNSUPPORTED
            if profile.startswith("unsupported")
            else Reason.RETRY_PROFILE_INCOMPATIBLE
        )
        assert check(connection, material, identifier).reason is expected


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize(
    "field", ["instructions", "criteria-order", "state", "model-association", "anchor"]
)
def test_recognized_snapshot_contradictions_precede_terminal_ineligibility(
    connection, kind, field
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        value = json.loads(material.input_snapshot_json)
        question = value["request"]["questions"][material.question_name]
        if field == "instructions":
            question["instructions"] += " altered"
        elif field == "criteria-order":
            question["criteria"] = dict(reversed(tuple(question["criteria"].items())))
        elif field == "state":
            value["request"]["state"]["invoice_item_name"] = "Different item"
        elif field == "model-association":
            value["request"]["model"] = "contradictory-model"
        else:
            value["anchor"]["revision_id"] = "contradictory-revision"
        identifier = failed(connection, material, input_snapshot_json=json.dumps(value))
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (result.claim_id,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)


@pytest.mark.parametrize(
    "changes",
    [
        {"completed_at": None},
        {"completed_at": (NOW - timedelta(seconds=1)).isoformat()},
        {"response_json": "{}"},
        {"error_json": '{"code":"UNKNOWN"}'},
    ],
)
def test_impossible_completion_is_history_corruption(connection, changes):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material, **changes)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize("linked", [False, True])
def test_failure_state_transition_requires_authoritative_evaluation_link(
    connection, kind, linked
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        identifier = failed(connection, material)
        context = failure_context(connection, material, identifier, linked=linked)
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        # A bare linked J2 fixture no longer establishes application-origin
        # authority; the original J1 linkage contract is unchanged.
        expected = (
            Reason.CONTEXT_UNPROVEN
            if linked and kind == "J2"
            else None
            if linked
            else Reason.RETRY_CONTEXT_UNPROVEN
        )
        assert facts.reason is expected
        assert facts.retry.source_anchor == material.anchor
        assert facts.snapshot.current.anchor == context.state.anchor
        assert snapshot(connection) == before


def test_named_failure_followed_by_later_success_is_not_superseded_by_assessment(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        later = failed(
            connection,
            material,
            error_json=None,
            response_json=response(material),
            started_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=3)).isoformat(),
        )
        assert check(connection, material, identifier).local_checks_passed
        assert (
            check(connection, material, later).reason
            is Reason.RETRY_NOT_TECHNICAL_FAILURE
        )
        failure_context(connection, material, identifier)
        assert check(connection, material, identifier).local_checks_passed


def test_current_context_link_to_another_evaluation_does_not_authorize_named_retry(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        other = failed(connection, material)
        failure_context(connection, material, other)
        assert (
            check(connection, material, identifier).reason
            is Reason.RETRY_CONTEXT_UNPROVEN
        )


def test_same_evidence_retry_renews_allowance_without_new_admission_or_count(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        assert check(connection, material, identifier).local_checks_passed
        other = insert_initial_claim(
            connection,
            raw_input=payload(
                invoice_number="consuming",
                invoice_item_amount="30000",
                requested_reimbursement="30000",
            ),
            submitted_at=NOW,
        )
        connection.execute(
            "UPDATE claims SET status='PROCESSABLE',state_version=2 WHERE claim_id=?",
            (other,),
        )
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        assert facts.reason is Reason.ALLOWANCE_EXCEEDED
        assert (
            facts.retry.source_anchor
            == material.anchor
            == facts.snapshot.current.anchor
        )
        assert facts.snapshot.current.counters.uncertain_item_corrections == 0
        assert snapshot(connection) == before


def test_named_failure_does_not_bypass_current_open_employee_action(connection):
    _, context = seed(connection)
    with write_transaction(connection):
        material = build_semantic_request(
            connection, claim_id=context.state.anchor.claim_id, question_kind="J1"
        )
        identifier = failed(connection, material)
        assert (
            check(connection, material, identifier).reason
            is Reason.EMPLOYEE_RESPONSE_REQUIRED
        )


def test_missing_required_linked_evaluation_is_integrity_failure_not_missing_selector(
    connection,
):
    result = admit(connection)
    connection.execute("BEGIN")
    try:
        connection.execute("PRAGMA defer_foreign_keys=ON")
        material = request(connection, result)
        failure_context(connection, material, "missing")
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, "missing")
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "error_type", [OverflowError, RecursionError, MemoryError, RuntimeError, ValueError]
)
def test_interpreter_unexpected_failures_propagate_original_identity(
    connection, monkeypatch, error_type
):
    result = admit(connection)
    failure = error_type("interpreter failure")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material, error_json=None, response_json="{}")
        pending = snapshot(connection)
        monkeypatch.setattr(retry, "interpret_semantic_response", fail)
        with pytest.raises(error_type) as caught:
            check(connection, material, identifier)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending


@pytest.mark.parametrize(
    "error_type",
    [
        OverflowError,
        RecursionError,
        MemoryError,
        RuntimeError,
        sqlite3.OperationalError,
    ],
)
def test_witness_acquisition_unexpected_failures_propagate_unchanged(
    connection, monkeypatch, error_type
):
    result = admit(connection)
    failure = error_type("witness failure")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        pending = snapshot(connection)
        monkeypatch.setattr(retry, "_retry_structure", fail)
        with pytest.raises(error_type) as caught:
            check(connection, material, identifier)
        assert caught.value is failure
        assert snapshot(connection) == pending and connection.in_transaction


@pytest.mark.parametrize("opaque", [False, True])
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "pending",
        "success",
        "unreliable",
        "stale",
        "diagnostic",
        "evidence",
        "source-status",
        "source-state",
        "diagnostic-kind",
    ],
)
def test_required_failure_association_rejects_known_contradictions(
    connection, opaque, named, case
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        changes = {}
        linked_material = material
        if case == "pending":
            changes = dict(completed_at=None, error_json=None)
        elif case in ("success", "unreliable"):
            changes = dict(
                error_json=None,
                response_json=response(material, reliable=case == "success"),
            )
        elif case in ("stale", "diagnostic"):
            changes = dict(write_disposition=case.upper())
        elif case == "evidence":
            envelope = json.loads(material.input_snapshot_json)
            envelope["anchor"]["evidence_version"] = 2
            changes = dict(input_snapshot_json=json.dumps(envelope))
        elif case == "source-status":
            linked_material = replace(
                material, anchor=replace(material.anchor, status="NEED_INFO")
            )
        elif case == "source-state":
            linked_material = replace(
                material, anchor=replace(material.anchor, state_version=2)
            )
        else:
            changes = dict(question_kind="J3")
        linked = failed(connection, linked_material, **changes)
        failure_context(connection, material, linked)
        if opaque:
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        if opaque and case in ("success", "unreliable"):
            # The opaque event establishes no failure assertion against which
            # an otherwise valid semantic result would be contradictory.
            facts = check(connection, material, linked if named else identifier)
            assert facts.reason is (
                Reason.RETRY_NOT_TECHNICAL_FAILURE
                if named
                else Reason.CONTEXT_FORMAT_UNSUPPORTED
            )
        else:
            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                check(connection, material, linked if named else identifier)
        assert snapshot(connection) == before and connection.in_transaction


@pytest.mark.parametrize("opaque", [False, True])
@pytest.mark.parametrize("content_failure", [False, True])
def test_other_valid_technical_failure_link_is_unproven_for_named_retry(
    connection, opaque, content_failure
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        # The association may concern either required question, not only the
        # kind selected for this retry.
        other_material = request(connection, result, "J2")
        changes = dict(error_json=None, response_json="{}") if content_failure else {}
        other = failed(connection, other_material, **changes)
        failure_context(connection, material, other)
        if opaque:
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        assert facts.reason is (
            Reason.CONTEXT_FORMAT_UNSUPPORTED if opaque else Reason.CONTEXT_UNPROVEN
        )
        assert facts.retry.evaluation_id == identifier
        assert snapshot(connection) == before


@pytest.mark.parametrize("opaque", [False, True])
def test_required_link_to_missing_record_raises_even_with_unsupported_context(
    connection, opaque
):
    result = admit(connection)
    connection.execute("BEGIN")
    try:
        connection.execute("PRAGMA defer_foreign_keys=ON")
        material = request(connection, result)
        identifier = failed(connection, material)
        failure_context(connection, material, "missing")
        if opaque:
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)
        assert snapshot(connection) == before
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "kind,profile", [("J1", "unsupported-format"), ("J2", "unsupported-version")]
)
@pytest.mark.parametrize(
    "blocker", [None, "STALE", "DIAGNOSTIC", "pending", "terminal"]
)
def test_unsupported_request_retains_examined_metadata_without_retry_provenance(
    connection, kind, profile, blocker
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        if blocker == "terminal":
            material = replace(
                material, anchor=replace(material.anchor, status="PROCESSABLE")
            )
        envelope = json.loads(material.input_snapshot_json)
        envelope.update(
            format="future"
        ) if profile == "unsupported-format" else envelope.update(version=99)
        changes = dict(input_snapshot_json=json.dumps(envelope))
        if blocker in ("STALE", "DIAGNOSTIC"):
            changes["write_disposition"] = blocker
        elif blocker == "pending":
            changes.update(completed_at=None, error_json=None)
        identifier = failed(connection, material, **changes)
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        assert (
            facts.reason
            is {
                None: Reason.RETRY_SNAPSHOT_UNSUPPORTED,
                "STALE": Reason.RETRY_STALE,
                "DIAGNOSTIC": Reason.RETRY_ROLE_INELIGIBLE,
                "pending": Reason.RETRY_NOT_TECHNICAL_FAILURE,
                "terminal": Reason.RETRY_ROLE_INELIGIBLE,
            }[blocker]
        )
        assert facts.retry is None
        assert facts.examined_retry_evaluation_id == identifier
        metadata = facts.examined_retry_metadata
        assert metadata.source_anchor == material.anchor
        assert (metadata.completed_at is None) is (blocker == "pending")
        assert metadata.write_disposition == changes.get("write_disposition")
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "kind,stage,error_type",
    [
        ("J1", "definition", KeyError),
        ("J1", "definition", TypeError),
        ("J2", "definition", ValueError),
        ("J2", "definition", RuntimeError),
        ("J1", "construction", OverflowError),
        ("J2", "construction", RecursionError),
    ],
)
def test_application_definition_and_construction_failures_escape_unchanged(
    connection, monkeypatch, kind, stage, error_type
):
    result = admit(connection)
    failure = error_type("application-owned failure")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        material = request(connection, result, kind)
        identifier = failed(connection, material)
        before = snapshot(connection)
        if stage == "construction":
            monkeypatch.setattr(retry, "ConstructedRequest", fail)
        else:
            monkeypatch.setattr(
                retry.requests,
                "_validate_j1_definition" if kind == "J1" else "_j2_instructions",
                fail,
            )
        with pytest.raises(error_type) as caught:
            check(connection, material, identifier)
        assert caught.value is failure
        assert snapshot(connection) == before and connection.in_transaction


@pytest.mark.parametrize("opaque", [False, True])
def test_required_link_to_different_evidence_row_is_malformed(connection, opaque):
    result = admit(connection)
    connection.execute("BEGIN")
    try:
        connection.execute("PRAGMA defer_foreign_keys=ON")
        material = request(connection, result)
        identifier = failed(connection, material)
        other_material = replace(
            material, anchor=replace(material.anchor, evidence_version=2)
        )
        linked = failed(connection, other_material)
        failure_context(connection, material, linked)
        if opaque:
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)
        assert snapshot(connection) == before
    finally:
        connection.execute("ROLLBACK")


def test_success_link_in_employee_action_context_is_not_a_failure_assertion(connection):
    _, context = seed(connection)
    with write_transaction(connection):
        material = build_semantic_request(
            connection, claim_id=context.state.anchor.claim_id, question_kind="J1"
        )
        identifier = failed(connection, material)
        decision = failed(
            connection, material, error_json=None, response_json=response(material)
        )
        connection.execute("DROP TRIGGER IF EXISTS events_no_update")
        connection.execute(
            "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
            (decision, context.obligation.origin_event_id),
        )
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        assert facts.reason is Reason.EMPLOYEE_RESPONSE_REQUIRED
        assert snapshot(connection) == before


@pytest.mark.parametrize("case", ["pending", "stale", "completion", "failure-code"])
def test_opaque_context_and_request_do_not_hide_known_failure_facts(connection, case):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        identifier = failed(connection, material)
        changes = dict(input_snapshot_json='{"format":"future"}')
        if case == "pending":
            changes.update(completed_at=None, error_json=None)
        elif case == "stale":
            changes.update(write_disposition="STALE")
        elif case == "completion":
            changes.update(completed_at=(NOW - timedelta(seconds=1)).isoformat())
        else:
            changes.update(error_json='{"code":"UNKNOWN"}')
        linked = failed(connection, material, **changes)
        failure_context(connection, material, linked)
        change_event(
            connection,
            "failure-context",
            lambda doc: doc["context_after"].update(version=99),
        )
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)
        assert snapshot(connection) == before


@pytest.mark.parametrize("opaque", [False, True])
def test_required_failure_link_to_another_claim_is_malformed(connection, opaque):
    result = admit(connection)
    other = admit(connection, invoice_number="other")
    connection.execute("BEGIN")
    try:
        connection.execute("PRAGMA defer_foreign_keys=ON")
        material = request(connection, result)
        identifier = failed(connection, material)
        linked = failed(connection, request(connection, other))
        failure_context(connection, material, linked)
        if opaque:
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            check(connection, material, identifier)
        assert snapshot(connection) == before
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize("kind", ["J1", "J2"])
@pytest.mark.parametrize("same_state", [False, True])
def test_correction_available_association_is_not_a_failure_transition(
    connection, kind, same_state
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result, kind)
        identifier = failed(connection, material)
        failure_context(connection, material, identifier)
        change_event(
            connection,
            "failure-context",
            lambda doc: doc["context_after"]["anchor"].update(
                reason_code="CORRECTION_AVAILABLE"
            ),
        )
        connection.execute(
            "UPDATE claims SET reason_code='CORRECTION_AVAILABLE' WHERE claim_id=?",
            (result.claim_id,),
        )
        if same_state:
            identifier = failed(connection, request(connection, result, kind))
            connection.execute(
                "UPDATE claim_events SET evaluation_id=? WHERE event_id='failure-context'",
                (identifier,),
            )
        before = snapshot(connection)
        facts = check(connection, material, identifier)
        if kind == "J2":
            assert facts.snapshot.context is None
            assert facts.reason is Reason.CONTEXT_UNPROVEN
        else:
            assert facts.snapshot.context.context.mode is ContextMode.NO_EMPLOYEE_ACTION
            assert facts.reason is Reason.RETRY_CONTEXT_UNPROVEN
        assert facts.allowance is None
        assert snapshot(connection) == before


@pytest.mark.parametrize("opaque", [None, "current", "previous"])
def test_prior_semantic_success_is_not_reclassified_by_current_failure_reason(
    connection, opaque
):
    result = admit(connection)
    with write_transaction(connection):
        material = request(connection, result)
        success = failed(
            connection, material, error_json=None, response_json=response(material)
        )
        previous = failure_context(connection, material, success)
        change_event(
            connection,
            "failure-context",
            lambda doc: doc["context_after"]["anchor"].update(
                reason_code="CORRECTION_AVAILABLE"
            ),
        )
        connection.execute(
            "UPDATE claims SET reason_code='CORRECTION_AVAILABLE' WHERE claim_id=?",
            (result.claim_id,),
        )
        current_material = request(connection, result)
        identifier = failed(connection, current_material)
        current = replace(
            previous,
            state=replace(
                previous.state, anchor=replace(previous.state.anchor, state_version=3)
            ),
            previous_context_event_id="failure-context",
        )
        insert_context_event(
            connection,
            "current-failure",
            current,
            from_status="HUMAN_REVIEW",
            mutate=(lambda doc: doc["context_after"].update(version=99))
            if opaque == "current"
            else None,
        )
        connection.execute(
            "UPDATE claim_events SET evaluation_id=? WHERE event_id='current-failure'",
            (identifier,),
        )
        connection.execute(
            "UPDATE claims SET state_version=3,reason_code='TECHNICAL_FAILURE' WHERE claim_id=?",
            (result.claim_id,),
        )
        if opaque == "previous":
            change_event(
                connection,
                "failure-context",
                lambda doc: doc["context_after"].update(version=99),
            )
        before = snapshot(connection)
        facts = check(connection, current_material, identifier)
        assert facts.reason is (Reason.CONTEXT_FORMAT_UNSUPPORTED if opaque else None)
        assert snapshot(connection) == before
