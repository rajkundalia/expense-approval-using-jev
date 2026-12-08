"""Production J2 application, strict values, clarification and historical receipts."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_j1_application import captured as captured_j1
from test_revision_admission_execution import attempt
from test_revision_context import NOW, payload
from test_semantic_prerequisite_reader import anchor, snapshot
from test_semantic_prerequisite_retry import response

from expense_approval import j2_application as app
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.revision_admission import RevisionOutcome
from expense_approval.revision_context import ContextMode, read_active_revision_context
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "j2.sqlite3"
    initialize_database(path)
    with connect_database(path) as connected:
        yield connected


def captured(
    connection,
    *,
    claim_id=None,
    label="UNCLEAR",
    reliable=True,
    failure=None,
    body=None,
    seconds=20,
    settings=None,
    retry=None,
):
    if claim_id is None:
        claim_id = captured_j1(connection).assessment.target_anchor.claim_id
    with write_transaction(connection):
        admitted = admit_semantic_execution(
            connection,
            evaluation_id=str(uuid4()),
            evaluation_run_id="j2-run",
            target=anchor(connection, claim_id),
            question_kind="J2",
            settings=settings or Settings(),
            admitted_at=NOW + timedelta(seconds=seconds),
            retry_evaluation_id=retry,
        )
        assert admitted.admission is not None, admitted
        request = admitted.assessment.request
        if failure is None and body is None:
            data = json.loads(response(request, reliable=reliable))
            answer = data["answers"][request.question_name]
            answer["choice"] = label
            answer["probabilities"] = {
                name: 0.9
                if name == label
                else 0.1
                if name == next(name for name, _ in request.criteria if name != label)
                else 0
                for name, _ in request.criteria
            }
            body = json.dumps(data)
        capture_semantic_completion(
            connection,
            evaluation_id=admitted.admission.evaluation_id,
            claim_id=claim_id,
            completed_at=NOW + timedelta(seconds=seconds + 1),
            response_json=body,
            failure_code=failure,
        )
    return admitted.admission


def apply(connection, source, **changes):
    args = dict(
        operation_id=str(uuid4()),
        evaluation_id=source.evaluation_id,
        target=source.assessment.target_anchor,
        settings=Settings(),
        occurred_at=source.admitted_at + timedelta(seconds=5),
    )
    args.update(changes)
    return app.apply_j2_outcome(connection, **args)


def respond(connection, result, **changes):
    record = result.record
    invoice = connection.execute(
        "SELECT normalized_invoice_number FROM claims WHERE claim_id=?",
        (record.command.target.claim_id,),
    ).fetchone()[0]
    return attempt(
        connection,
        record.issued_context_event_id,
        record.context_after.context,
        action=record.context_after.context.obligation.action,
        raw_input=payload(invoice_number=invoice, **changes),
        occurred_at=record.command.occurred_at + timedelta(seconds=1),
    )


@pytest.mark.parametrize("label", ["SUPPORTED", "UNRELATED", "INCONSISTENT", "UNCLEAR"])
@pytest.mark.parametrize("reliable", [False, True])
def test_routing_history_and_replay(connection, label, reliable):
    source = captured(connection, label=label, reliable=reliable)
    with write_transaction(connection):
        result = apply(connection, source)
        record = result.record
        expected = (
            "J2_SUPPORTED"
            if reliable and label == "SUPPORTED"
            else "J2_UNRELATED"
            if reliable and label == "UNRELATED"
            else "J2_INCONSISTENT"
            if reliable and label == "INCONSISTENT"
            else "J2_UNCLEAR"
            if label == "UNCLEAR"
            else "J2_UNRELIABLE"
        )
        assert record.reason == expected
        assert record.before.counters == record.after.counters
        assert app.decode_j2_application(app.encode_j2_application(record)) == record
        assert (
            app.read_j2_application(
                connection, operation_id=record.command.operation_id
            )
            == record
        )
        replay = apply(connection, source, operation_id=record.command.operation_id)
        assert (
            replay.replayed
            and replay.record == record
            and replay.next_step_anchor is None
        )
        duplicate = apply(connection, source)
        assert duplicate.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED
        assert duplicate.record.canonical_operation_id == record.command.operation_id
        if expected in ("J2_UNCLEAR", "J2_UNRELIABLE"):
            lookup = read_active_revision_context(
                connection,
                claim_id=record.command.target.claim_id,
                context_event_id=record.issued_context_event_id,
            )
            assert lookup.context == record.context_after.context
            assert lookup.context.mode is ContextMode.OPEN_EMPLOYEE_ACTION


@pytest.mark.parametrize("last", ["SUPPORTED", "UNRELATED", "INCONSISTENT", "UNCLEAR"])
def test_complete_two_response_loop(connection, last):
    first = captured(connection)
    with write_transaction(connection):
        issued = apply(connection, first)
        bad = respond(connection, issued, requested_reimbursement="999999")
        assert bad.outcome is RevisionOutcome.INVALID
        accepted = respond(connection, issued)
        assert accepted.outcome is RevisionOutcome.ADMITTED
        assert accepted.after.counters.semantic_responses == 1
    second = captured(
        connection, claim_id=first.assessment.target_anchor.claim_id, seconds=40
    )
    with write_transaction(connection):
        repeated = apply(connection, second)
        assert (
            repeated.record.issued_question.event_id
            != issued.record.issued_question.event_id
        )
        accepted2 = respond(connection, repeated)
        assert accepted2.outcome is RevisionOutcome.ADMITTED
        assert accepted2.after.counters.semantic_responses == 2
    third = captured(
        connection,
        claim_id=first.assessment.target_anchor.claim_id,
        label=last,
        seconds=60,
    )
    with write_transaction(connection):
        final = apply(connection, third)
        assert final.record.reason == (
            "J2_SEMANTIC_LIMIT_REACHED" if last == "UNCLEAR" else "J2_" + last
        )
        assert final.record.issued_question is None
        assert (
            app.read_j2_application(
                connection, operation_id=final.record.command.operation_id
            )
            == final.record
        )


@pytest.mark.parametrize(
    "failure",
    [
        "TIMEOUT",
        "CONNECTION_ERROR",
        "PROVIDER_ERROR",
        "INVALID_RESPONSE",
        "REMOTE_OUTCOME_UNKNOWN",
    ],
)
def test_technical_referral_and_named_recovery(connection, failure):
    source = captured(connection, failure=failure)
    settings = Settings(jev_min_confidence=0.8)
    with write_transaction(connection):
        result = apply(connection, source, settings=settings)
        assert result.record.reason == "TECHNICAL_FAILURE"
        assert result.record.assessment.current_j1 is None
        assert (
            app.read_j2_application(
                connection, operation_id=result.record.command.operation_id
            )
            == result.record
        )
    retry = captured(
        connection,
        claim_id=source.assessment.target_anchor.claim_id,
        label="SUPPORTED",
        seconds=40,
        retry=source.evaluation_id,
    )
    with write_transaction(connection):
        result = apply(connection, retry)
        assert result.record.outcome is app.ApplicationOutcome.HANDOFF
        assert result.record.reason == "J2_SUPPORTED"
        assert (
            result.record.context_after.context.mode is ContextMode.AWAITING_EVALUATION
        )
        assert (
            app.read_j2_application(
                connection, operation_id=result.record.command.operation_id
            )
            == result.record
        )


def test_impossible_record_and_result_combinations(connection):
    source = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        result = apply(connection, source)
        with pytest.raises(ValueError):
            replace(result.record, outcome=app.ApplicationOutcome.APPLIED)
        with pytest.raises(ValueError):
            replace(result, replayed=True)
        with pytest.raises(ValueError):
            replace(result.record, recorded_handoff_anchor=None)
        with pytest.raises((TypeError, ValueError)):
            replace(result.record.assessment, outcome=app.AssessmentOutcome.BLOCKED)
        before = snapshot(connection)
        with pytest.raises(app.J2ApplicationConflict):
            apply(
                connection,
                source,
                operation_id=result.record.command.operation_id,
                settings=Settings(jev_min_confidence=0.8),
            )
        assert snapshot(connection) == before


@pytest.mark.parametrize("error_type", [TypeError, ValueError, KeyError, RuntimeError])
def test_unexpected_interpretation_dependency_failure_is_not_a_referral(
    connection, monkeypatch, error_type
):
    from expense_approval import _j2_application_assessment as assessment

    source = captured(connection)
    sentinel = error_type("unexpected interpreter dependency")

    def fail(*args, **kwargs):
        raise sentinel

    monkeypatch.setattr(assessment, "InterpretedChoice", fail)
    with write_transaction(connection):
        before = snapshot(connection)
        with pytest.raises(error_type) as error:
            apply(connection, source)
        assert error.value is sentinel
        assert snapshot(connection) == before
