"""Read-only provenance acquisition; fixtures are not outcome producers."""

import json
import sqlite3
from dataclasses import FrozenInstanceError, replace
from uuid import uuid4

import pytest
from test_revision_admission_execution import attempt, no_action_seed
from test_revision_context import (
    ACTIONS,
    NOW,
    insert_context_event,
    open_context,
    payload,
    seed,
)

import expense_approval._semantic_prerequisite_reader as reader
from expense_approval import initial_admission
from expense_approval.claim_changes import correct_claim
from expense_approval.claim_store import insert_initial_claim
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evidence import encode_raw_evidence
from expense_approval.revision_context import ContextMode, RequestReason
from expense_approval.semantic_prerequisites import (
    MalformedSemanticPrerequisiteHistory,
    PrerequisiteAnchorConflict,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteReason as Reason,
)
from expense_approval.semantic_requests import _acquire_current_evidence


@pytest.fixture(autouse=True)
def trusted_legacy_origin_premise(monkeypatch):
    """Legacy admission fixtures isolate fact-reader mechanics, not M16 issuance."""
    from expense_approval import _j2_application_origin

    monkeypatch.setattr(
        _j2_application_origin,
        "require_semantic_lineage",
        lambda connection, context: None,
    )


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "prerequisites.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as connected:
        yield connected


def admit(connection, **changes):
    with write_transaction(connection):
        return initial_admission.admit_initial_claim(
            connection,
            operation_id=str(uuid4()),
            raw_input=payload(**changes),
            submitted_at=NOW,
        )


def anchor(connection, claim_id):
    return _acquire_current_evidence(connection, claim_id=claim_id).anchor


def read(connection, claim_id):
    return reader._read_prerequisite_snapshot(
        connection, target=anchor(connection, claim_id)
    )


def snapshot(connection):
    cursor = connection.cursor()
    try:
        cursor.row_factory = None
        return tuple(
            tuple(cursor.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
            for table in ("claims", "claim_revisions", "claim_events", "evaluations")
        )
    finally:
        cursor.close()


def change_event(connection, event_id, mutate):
    connection.execute("DROP TRIGGER IF EXISTS events_no_update")
    row = connection.execute(
        "SELECT details_json FROM claim_events WHERE event_id=?", (event_id,)
    ).fetchone()
    value = json.loads(row[0])
    mutate(value)
    connection.execute(
        "UPDATE claim_events SET details_json=? WHERE event_id=?",
        (json.dumps(value), event_id),
    )


def replace_raw(connection, revision_id, raw):
    connection.execute("DROP TRIGGER IF EXISTS revisions_no_update")
    connection.execute(
        "UPDATE claim_revisions SET raw_evidence_json=? WHERE revision_id=?",
        (raw, revision_id),
    )


def test_initial_admission_retains_original_coordinates_and_all_current_facts(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        facts = read(connection, result.claim_id)
        assert facts.admission.event_id == result.event_id
        assert facts.admission.original_after_anchor == facts.current.anchor
        assert facts.admission.action == "INITIAL_ADMISSION"
        assert facts.admission.original_submitted_at == NOW
        assert facts.current.item_name == "Running shoes"
        assert facts.current.justification == "For running"
        assert facts.current.supported
        assert (
            facts.admission_reason
            is facts.context_reason
            is facts.evidence_reason
            is None
        )
        assert facts.context is None
        with pytest.raises(FrozenInstanceError):
            facts.current.item_name = "changed"
        assert not hasattr(facts, "eligible")


@pytest.mark.parametrize("reason", list(RequestReason))
def test_real_counted_admission_and_consumption_are_corroborated_without_recounting(
    connection, reason
):
    event, context = seed(connection, reason)
    with write_transaction(connection):
        result = attempt(connection, event, context, action=ACTIONS[reason])
        before = snapshot(connection)
        facts = read(connection, result.claim_id)
        assert facts.admission.original_after_anchor == result.after.anchor
        assert facts.admission.action == ACTIONS[reason].value
        assert facts.context.context.mode is ContextMode.AWAITING_EVALUATION
        assert facts.context.context.consumption.admission_event_id == result.event_id
        assert facts.context.context.consumption.obligation == context.obligation
        assert snapshot(connection) == before


def test_ordinary_admission_retains_open_obligation_without_deciding_eligibility(
    connection,
):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(
            connection, event, context, raw_input=payload(invoice_number="changed")
        )
        facts = read(connection, result.claim_id)
        assert facts.context.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION
        assert facts.context.context.obligation == context.obligation
        assert facts.admission.action == "ORDINARY_CORRECTION"


def test_later_state_only_context_preserves_initial_receipt_coordinates(connection):
    result = admit(connection)
    with write_transaction(connection):
        target = anchor(connection, result.claim_id)
        context = open_context(
            claim=result.claim_id, revision=target.revision_id, event="state-only"
        )
        context = replace(
            context,
            mode=ContextMode.NO_EMPLOYEE_ACTION,
            obligation=None,
            state=replace(context.state, reason_code="TECHNICAL_FAILURE"),
        )
        connection.execute(
            "UPDATE claims SET status='NEED_INFO',state_version=2,reason_code='TECHNICAL_FAILURE' WHERE claim_id=?",
            (result.claim_id,),
        )
        insert_context_event(connection, "state-only", context)
        facts = read(connection, result.claim_id)
        assert facts.admission.original_after_anchor == target
        assert facts.current.anchor.state_version == 2
        assert facts.context.event_id == "state-only"


@pytest.mark.parametrize("legacy_correction", [False, True])
def test_accepted_storage_without_application_admission_remains_unproven(
    connection, legacy_correction
):
    with write_transaction(connection):
        claim = insert_initial_claim(connection, raw_input=payload(), submitted_at=NOW)
        if legacy_correction:
            connection.execute(
                "UPDATE claims SET status='NEED_INFO',state_version=2 WHERE claim_id=?",
                (claim,),
            )
            correct_claim(
                connection,
                claim_id=claim,
                operation_id=str(uuid4()),
                action_kind="ORDINARY_CORRECTION",
                expected_status="NEED_INFO",
                expected_evidence_version=1,
                expected_state_version=2,
                raw_input=payload(),
                occurred_at=NOW,
            )
        facts = read(connection, claim)
        assert (
            facts.admission is None
            and facts.admission_reason is Reason.ADMISSION_UNPROVEN
        )


def test_revision_restriction_is_not_a_second_creator(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        admitted = attempt(connection, event, context)
        facts = read(connection, admitted.claim_id)
        restricted = attempt(
            connection,
            admitted.event_id,
            facts.context.context,
            raw_input=payload(
                invoice_item_amount="40000", requested_reimbursement="40000"
            ),
        )
        result = read(connection, admitted.claim_id)
        assert result.admission.event_id == admitted.event_id
        assert restricted.event_id in result.examined_admission_event_ids
        assert result.current.anchor.status == "POLICY_RESTRICTION"


@pytest.mark.parametrize("change", ["unknown-format", "unknown-version"])
def test_unsupported_receipt_remains_explicit(connection, change):
    result = admit(connection)
    with write_transaction(connection):
        change_event(
            connection,
            result.event_id,
            lambda value: value.update(
                {"format": "future"} if change == "unknown-format" else {"version": 99}
            ),
        )
        facts = read(connection, result.claim_id)
        assert facts.admission is None
        assert facts.admission_reason is Reason.ADMISSION_FORMAT_UNSUPPORTED


@pytest.mark.parametrize(
    "field,value",
    [
        ("claim_id", "other"),
        ("revision_id", "other"),
        ("evidence_version_after", 2),
        ("state_version_after", 2),
        ("original_submission_date", "2026-10-30"),
    ],
)
def test_initial_receipt_contradictions_raise(connection, field, value):
    result = admit(connection)
    with write_transaction(connection):
        change_event(
            connection,
            result.event_id,
            lambda doc: doc["result"].update({field: value}),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


def test_duplicate_creator_raises_even_if_receipt_unknown(connection):
    result = admit(connection)
    with write_transaction(connection):
        connection.execute(
            "INSERT INTO claim_events SELECT 'duplicate',claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,'{}' FROM claim_events WHERE event_id=?",
            (result.event_id,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


@pytest.mark.parametrize(
    "field", ["item", "justification", "identity", "money", "date", "key", "unrelated"]
)
def test_incomplete_capture_projection_authority_and_required_text(connection, field):
    raw = payload()
    name = {
        "item": "invoice_item_name",
        "justification": "employee_justification",
        "identity": "employee_id",
        "money": "invoice_item_amount",
        "date": "invoice_date",
        "unrelated": "unused",
    }.get(field)
    if field == "unrelated":
        # Accepted inputs cannot contain extras; an incomplete unrelated capture
        # here is an identity projection backed by the existing storage boundary.
        name = "merchant_name"
    if field == "key":

        class Key(str):
            pass

        raw[Key("invoice_item_name")] = raw.pop("invoice_item_name")
    else:
        # Produce a legitimate accepted scalar subclass with incomplete capture.
        if field in ("money",):
            from decimal import Decimal

            class Value(Decimal):
                pass

            raw[name] = Value("1200")
        elif field == "date":
            from datetime import date

            class Value(date):
                pass

            raw[name] = Value(2026, 10, 1)
        else:

            class Value(str):
                pass

            raw[name] = Value(raw[name])
    with write_transaction(connection):
        result = initial_admission.admit_initial_claim(
            connection, operation_id=str(uuid4()), raw_input=raw, submitted_at=NOW
        )
        facts = read(connection, result.claim_id)
        assert facts.current.supported == (
            field not in ("item", "justification", "key")
        )
        assert facts.admission is not None


def test_unsupported_text_does_not_hide_category_contradiction(connection):
    result = admit(connection)
    with write_transaction(connection):
        raw = encode_raw_evidence(
            payload(invoice_item_name=object(), reimbursement_category="SMARTPHONE")
        )
        replace_raw(connection, result.revision_id, raw)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


@pytest.mark.parametrize("change", ["missing-predecessor", "counter", "current-anchor"])
def test_context_integrity_raises_even_when_admission_is_missing(connection, change):
    event, context = seed(connection)
    with write_transaction(connection):

        def mutate(doc):
            value = doc["context_after"]
            if change == "missing-predecessor":
                value["previous_context_event_id"] = "absent"
            elif change == "counter":
                value["counters"]["uncertain_item_corrections"] = 1
            else:
                value["anchor"]["state_version"] = 3

        change_event(connection, event, mutate)
        if change == "current-anchor":
            # A supported later transition cannot silently detach an otherwise
            # contradictory current projection: use an exact-state mismatch.
            connection.execute(
                "UPDATE claims SET state_version=3 WHERE claim_id=?",
                (context.state.anchor.claim_id,),
            )
            change_event(
                connection,
                event,
                lambda doc: doc["context_after"]["anchor"].update(
                    {"status": "HUMAN_REVIEW"}
                ),
            )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, context.state.anchor.claim_id)


def test_unknown_context_does_not_hide_another_known_context_contradiction(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        other = replace(
            context,
            state=replace(
                context.state, anchor=replace(context.state.anchor, state_version=3)
            ),
            previous_context_event_id="absent",
        )
        insert_context_event(connection, "bad-known", other)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, context.state.anchor.claim_id)


def test_unsupported_context_is_not_conflated_with_missing_context(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        facts = read(connection, context.state.anchor.claim_id)
        assert (
            facts.context is None
            and facts.context_reason is Reason.CONTEXT_FORMAT_UNSUPPORTED
        )


def test_target_conflict_precedes_malformed_receipt_and_missing_claim_propagates(
    connection,
):
    result = admit(connection)
    with write_transaction(connection):
        target = anchor(connection, result.claim_id)
        change_event(connection, result.event_id, lambda doc: doc.clear())
        with pytest.raises(PrerequisiteAnchorConflict):
            reader._read_prerequisite_snapshot(
                connection, target=replace(target, state_version=2)
            )
        with pytest.raises(LookupError):
            reader._read_prerequisite_snapshot(
                connection, target=replace(target, claim_id="absent")
            )


def test_connection_requirements(connection):
    result = admit(connection)
    target = anchor(connection, result.claim_id)
    with pytest.raises(ValueError):
        reader._read_prerequisite_snapshot(connection, target=target)
    with write_transaction(connection):
        with pytest.raises(TypeError):
            reader._read_prerequisite_snapshot(None, target=target)
        with pytest.raises(TypeError):
            reader._read_prerequisite_snapshot(connection, target=None)
        connection.text_factory = bytes
        with pytest.raises(ValueError):
            reader._read_prerequisite_snapshot(connection, target=target)
        connection.text_factory = str


def test_deferred_snapshot_preserves_pending_work_and_all_settings(connection):
    original = snapshot(connection)
    connection.execute("BEGIN")
    try:
        result = initial_admission.admit_initial_claim(
            connection, operation_id=str(uuid4()), raw_input=payload(), submitted_at=NOW
        )
        target = anchor(connection, result.claim_id)
        pending = snapshot(connection)
        changes = connection.total_changes

        def factory(cursor, row):
            return list(row)

        connection.row_factory = factory
        statements = []
        connection.set_trace_callback(statements.append)
        reader._read_prerequisite_snapshot(connection, target=target)
        connection.set_trace_callback(None)
        assert connection.in_transaction and connection.total_changes == changes
        assert connection.row_factory is factory and connection.text_factory is str
        assert snapshot(connection) == pending
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    finally:
        connection.set_trace_callback(None)
        connection.execute("ROLLBACK")
    assert snapshot(connection) == original


def test_wal_snapshot_remains_consistent_after_other_connection_changes_context(
    path, connection
):
    result = admit(connection)
    target = anchor(connection, result.claim_id)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("BEGIN")
    try:
        assert read(connection, result.claim_id).admission is not None
        with connect_database(path) as writer, write_transaction(writer):
            writer.execute(
                "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
                (result.claim_id,),
            )
        assert (
            reader._read_prerequisite_snapshot(connection, target=target).current.anchor
            == target
        )
    finally:
        connection.execute("ROLLBACK")
    connection.execute("BEGIN")
    try:
        with pytest.raises(PrerequisiteAnchorConflict):
            reader._read_prerequisite_snapshot(connection, target=target)
    finally:
        connection.execute("ROLLBACK")


@pytest.mark.parametrize(
    "stage,error",
    [
        ("_current_evidence", sqlite3.OperationalError),
        ("_read_contexts", OverflowError),
        ("_read_contexts", RecursionError),
        ("_read_admission", MemoryError),
        ("_read_admission", RuntimeError),
    ],
)
def test_unexpected_failure_identity_no_writes_or_transaction_changes(
    connection, monkeypatch, stage, error
):
    result = admit(connection)
    failure = error("injected")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        pending = snapshot(connection)
        monkeypatch.setattr(reader, stage, fail)
        with pytest.raises(error) as caught:
            read(connection, result.claim_id)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending


@pytest.mark.parametrize(
    "error", [OverflowError, RecursionError, MemoryError, RuntimeError]
)
def test_factored_receipt_core_preserves_resource_failures_but_legacy_wrapper_keeps_boundary(
    connection, monkeypatch, error
):
    result = admit(connection)
    failure = error("receipt stage")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        monkeypatch.setattr(initial_admission, "_corroborate_initial_receipt", fail)
        with pytest.raises(error) as caught:
            read(connection, result.claim_id)
        assert caught.value is failure
        event = initial_admission._one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (result.event_id,),
        )
        if error in (OverflowError, RecursionError):
            from expense_approval.claim_changes import MalformedOperationReceipt

            with pytest.raises(MalformedOperationReceipt):
                initial_admission._read_initial_receipt(connection, event)
        else:
            with pytest.raises(error) as caught:
                initial_admission._read_initial_receipt(connection, event)
            assert caught.value is failure


@pytest.mark.parametrize(
    "field,value",
    [
        ("claim_id", "other"),
        ("action", "SEMANTIC_RESPONSE"),
        ("expected_state_version", 99),
    ],
)
def test_unsupported_context_cannot_hide_known_revision_request_contradictions(
    connection, field, value
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        change_event(
            connection,
            result.event_id,
            lambda doc: doc["request"].update({field: value}),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


@pytest.mark.parametrize(
    "field,value",
    [
        ("invoice_item_amount", "1201"),
        ("employee_id", "other"),
        ("invoice_date", "2026-10-02"),
        ("invoice_line_number", 2),
    ],
)
def test_known_capture_projection_disagreement_is_integrity_failure(
    connection, field, value
):
    result = admit(connection)
    with write_transaction(connection):
        raw = encode_raw_evidence(payload(**{field: value}))
        replace_raw(connection, result.revision_id, raw)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


def test_missing_required_immutable_storage_event_raises(connection):
    result = admit(connection)
    with write_transaction(connection):
        connection.execute("DROP TRIGGER events_no_delete")
        connection.execute(
            "DELETE FROM claim_events WHERE event_id=?",
            (result.initial_storage_event_id,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


@pytest.mark.parametrize(
    "error", [OverflowError, RecursionError, MemoryError, RuntimeError]
)
def test_revision_receipt_core_resource_errors_escape_original(
    connection, monkeypatch, error
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        failure = error("revision receipt")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(reader.replay, "_corroborate_revision_receipt", fail)
        pending = snapshot(connection)
        with pytest.raises(error) as caught:
            read(connection, result.claim_id)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending


@pytest.mark.parametrize(
    "error", [OverflowError, RecursionError, MemoryError, RuntimeError]
)
def test_context_evidence_reader_resource_errors_escape_original(
    connection, monkeypatch, error
):
    event, context = seed(connection)
    failure = error("historical context field reading")

    def fail(*args, **kwargs):
        raise failure

    with write_transaction(connection):
        monkeypatch.setattr(reader, "_context_fields", fail)
        pending = snapshot(connection)
        with pytest.raises(error) as caught:
            read(connection, context.state.anchor.claim_id)
        assert caught.value is failure
        assert connection.in_transaction and snapshot(connection) == pending


@pytest.mark.parametrize("change", ["missing", "unsupported", "contradiction"])
def test_embedded_before_context_is_checked_even_if_actual_history_is_unsupported(
    connection, change
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )

        def mutate(doc):
            if change == "missing":
                doc["context_before"] = None
            elif change == "unsupported":
                doc["context_before"]["version"] = 99
            else:
                doc["context_before"]["anchor"]["reason_code"] = "different"

        change_event(connection, result.event_id, mutate)
        if change == "unsupported":
            facts = read(connection, result.claim_id)
            assert facts.admission is None
            assert facts.admission_reason is Reason.ADMISSION_FORMAT_UNSUPPORTED
        else:
            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                read(connection, result.claim_id)


@pytest.mark.parametrize(
    "corruption", ["financial-request", "financial-period", "unexpected-attempt"]
)
def test_s1_f1_opaque_context_cannot_hide_independent_receipt_corruption(
    connection, corruption
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )

        def mutate(doc):
            if corruption == "financial-request":
                doc["result"]["allowance"]["requested"] = "900"
            elif corruption == "financial-period":
                doc["result"]["allowance"]["period"]["year"] = 2025
            else:
                doc["attempt_event_id"] = "unexpected"

        change_event(connection, result.event_id, mutate)
        before = snapshot(connection)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)
        assert connection.in_transaction and snapshot(connection) == before


def test_s1_f1_opaque_context_cannot_hide_missing_restriction_attempt_link(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        accepted = attempt(connection, event, context)
        current = read(connection, accepted.claim_id).context.context
        restricted = attempt(
            connection,
            accepted.event_id,
            current,
            raw_input=payload(
                invoice_item_amount="40000", requested_reimbursement="40000"
            ),
        )
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        change_event(
            connection,
            restricted.event_id,
            lambda doc: doc.update({"attempt_event_id": None}),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, accepted.claim_id)


def test_s1_f2_opaque_context_cannot_hide_invalid_known_root(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        insert_context_event(
            connection,
            "opaque",
            replace(
                context,
                state=replace(
                    context.state, anchor=replace(context.state.anchor, state_version=3)
                ),
            ),
            mutate=lambda doc: doc["context_after"].update({"version": 99}),
        )
        connection.execute("DROP TRIGGER IF EXISTS events_no_update")
        connection.execute(
            "UPDATE claim_events SET event_kind='CLAIM_REVISION_ADMITTED' WHERE event_id=?",
            (event,),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, context.state.anchor.claim_id)


def test_s1_f2_opaque_predecessor_cannot_hide_invalid_semantic_decision_kind(
    connection,
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        change_event(
            connection,
            result.event_id,
            lambda doc: doc["context_after"].update(
                {"last_semantic_decision_event_id": result.event_id}
            ),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


def test_s1_f2_opaque_origin_cannot_hide_wrong_accepting_event_kind(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(
            connection, event, context, action=ACTIONS[RequestReason.J1_UNRELIABLE]
        )
        accepted = read(connection, result.claim_id).context.context
        fake = replace(
            accepted,
            mode=ContextMode.NO_EMPLOYEE_ACTION,
            consumption=None,
            state=replace(
                accepted.state,
                anchor=replace(accepted.state.anchor, state_version=4),
                reason_code="TECHNICAL_FAILURE",
            ),
            previous_context_event_id=result.event_id,
        )
        insert_context_event(
            connection, "wrong-acceptor", fake, from_status=accepted.state.anchor.status
        )
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        change_event(
            connection,
            result.event_id,
            lambda doc: doc["context_after"]["consumption"].update(
                {"admission_event_id": "wrong-acceptor"}
            ),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


def test_s1_f1_unsupported_capture_cannot_hide_financial_candidate_mismatch(connection):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        result = attempt(connection, event, context)
        raw = json.loads(
            connection.execute(
                "SELECT raw_evidence_json FROM claim_revisions WHERE revision_id=?",
                (result.after.anchor.revision_id,),
            ).fetchone()[0]
        )
        raw["version"] = 99
        raw = json.dumps(raw)
        replace_raw(connection, result.after.anchor.revision_id, raw)

        def mutate(doc):
            doc["request"]["raw_evidence_json"] = raw
            doc["result"]["allowance"]["requested"] = "900"

        change_event(connection, result.event_id, mutate)
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


@pytest.mark.parametrize("corruption", ["attempt-disposition", "attempt-event-owner"])
def test_s1_f1_opaque_context_preserves_auxiliary_attempt_associations(
    connection, corruption
):
    event, context = no_action_seed(connection)
    with write_transaction(connection):
        accepted = attempt(connection, event, context)
        current = read(connection, accepted.claim_id).context.context
        restricted = attempt(
            connection,
            accepted.event_id,
            current,
            raw_input=payload(
                invoice_item_amount="40000", requested_reimbursement="40000"
            ),
        )
        change_event(
            connection, event, lambda doc: doc["context_after"].update({"version": 99})
        )
        if corruption == "attempt-disposition":
            connection.execute("DROP TRIGGER revisions_no_update")
            connection.execute(
                "UPDATE claim_revisions SET disposition='INVALID' WHERE revision_id=?",
                (restricted.attempted_revision_id,),
            )
        else:
            document = json.loads(
                connection.execute(
                    "SELECT details_json FROM claim_events WHERE event_id=?",
                    (restricted.event_id,),
                ).fetchone()[0]
            )
            change_event(
                connection,
                document["attempt_event_id"],
                lambda doc: doc.update({"operation_event_id": "other"}),
            )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, accepted.claim_id)


def test_s1_f2_opaque_transition_cannot_reopen_known_consumed_obligation(connection):
    event, context = seed(connection)
    with write_transaction(connection):
        result = attempt(
            connection, event, context, action=ACTIONS[RequestReason.J1_UNRELIABLE]
        )
        accepted = read(connection, result.claim_id).context.context
        opaque = replace(
            accepted,
            mode=ContextMode.NO_EMPLOYEE_ACTION,
            consumption=None,
            state=replace(
                accepted.state,
                anchor=replace(accepted.state.anchor, state_version=4),
                reason_code="TECHNICAL_FAILURE",
            ),
            previous_context_event_id=result.event_id,
        )
        insert_context_event(
            connection,
            "opaque",
            opaque,
            from_status=accepted.state.anchor.status,
            mutate=lambda doc: doc["context_after"].update({"version": 99}),
        )
        reopened = replace(
            context,
            state=replace(
                context.state,
                anchor=replace(accepted.state.anchor, state_version=5),
                counters=accepted.state.counters,
            ),
            previous_context_event_id="opaque",
        )
        insert_context_event(
            connection, "reopened", reopened, from_status=accepted.state.anchor.status
        )
        connection.execute(
            "UPDATE claims SET state_version=5,reason_code=? WHERE claim_id=?",
            (reopened.state.reason_code, result.claim_id),
        )
        with pytest.raises(MalformedSemanticPrerequisiteHistory):
            read(connection, result.claim_id)


class _IncompleteItem(str):
    """Accepted text whose raw capture deliberately remains incomplete."""


@pytest.mark.parametrize(
    "category,contradiction", [("SMARTPHONE", True), ("WELLNESS", False)]
)
def test_partial_item_capture_preserves_supported_obligation_category_check(
    connection, category, contradiction
):
    _, context = seed(
        connection,
        raw_input=payload(
            invoice_item_name=_IncompleteItem("Running shoes"),
            reimbursement_category=category,
        ),
    )
    with write_transaction(connection):
        before = snapshot(connection)
        if contradiction:
            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                read(connection, context.state.anchor.claim_id)
        else:
            facts = read(connection, context.state.anchor.claim_id)
            assert (
                facts.context is None
                and facts.context_reason is Reason.CONTEXT_UNPROVEN
            )
        assert connection.in_transaction and snapshot(connection) == before


@pytest.mark.parametrize("position", ["before", "after", "both"])
@pytest.mark.parametrize("contradiction", [True, False])
def test_partial_item_capture_preserves_carried_consumption_category_check(
    connection, position, contradiction
):
    event, context = seed(connection)
    with write_transaction(connection):
        accepted = attempt(
            connection, event, context, action=ACTIONS[RequestReason.J1_UNRELIABLE]
        )
        after_context = read(connection, accepted.claim_id).context.context
        carried = attempt(connection, accepted.event_id, after_context)
        for result, incomplete, category in (
            (accepted, position in ("before", "both"), "WELLNESS"),
            (
                carried,
                position in ("after", "both"),
                "SMARTPHONE" if contradiction else "WELLNESS",
            ),
        ):
            raw = encode_raw_evidence(
                payload(
                    invoice_item_name=_IncompleteItem("Running shoes")
                    if incomplete
                    else "Running shoes",
                    reimbursement_category=category,
                )
            )
            replace_raw(connection, result.after.anchor.revision_id, raw)
            connection.execute(
                "UPDATE claim_revisions SET reimbursement_category=? WHERE revision_id=?",
                (category, result.after.anchor.revision_id),
            )

            def mutate(doc, raw=raw, category=category):
                doc["request"]["raw_evidence_json"] = raw
                if category == "SMARTPHONE":
                    doc["result"]["allowance"].update(
                        category=category, cap="100000", remaining="100000"
                    )

            change_event(connection, result.event_id, mutate)
        before = snapshot(connection)
        if contradiction:
            with pytest.raises(MalformedSemanticPrerequisiteHistory):
                read(connection, carried.claim_id)
        else:
            facts = read(connection, carried.claim_id)
            assert (
                facts.context is None
                and facts.context_reason is Reason.CONTEXT_UNPROVEN
            )
        assert connection.in_transaction and snapshot(connection) == before
