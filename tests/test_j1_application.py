"""Slice 1 contracts and historical fixtures; fixtures issue no production authority."""

import json
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_historical_j1_reader import record as legacy_record
from test_revision_context import NOW, document
from test_semantic_prerequisite_reader import admit, anchor, snapshot
from test_semantic_prerequisite_retry import response

from expense_approval import _j1_application_history as history
from expense_approval import j1_application as app
from expense_approval.allowance_policy import assess_allowance
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.decision_policy import (
    PolicyAction,
    PolicyReason,
    PolicyRecommendation,
)
from expense_approval.revision_admission import RevisionCounters, RevisionState
from expense_approval.revision_context import (
    ContextMode,
    RequestReason,
    ResponseObligation,
    RevisionContext,
)
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus,
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.semantic_requests import build_semantic_request
from expense_approval.settings import Settings


@pytest.fixture
def connection(tmp_path):
    path = tmp_path / "application.sqlite3"
    initialize_database(path)
    with connect_database(path) as c:
        yield c


def captured(
    c,
    *,
    label="WELLNESS",
    reliable=True,
    failure=None,
    body=None,
    existing_claim_id=None,
    retry_evaluation_id=None,
    admitted_at=None,
):
    claim_id = existing_claim_id or admit(c, invoice_number=str(uuid4())).claim_id
    admitted_at = admitted_at or NOW + timedelta(seconds=10)
    with write_transaction(c):
        admitted = admit_semantic_execution(
            c,
            evaluation_id=str(uuid4()),
            evaluation_run_id="run",
            target=anchor(c, claim_id),
            question_kind="J1",
            settings=Settings(),
            admitted_at=admitted_at,
            retry_evaluation_id=retry_evaluation_id,
        )
        request = admitted.assessment.request
        if body is None and failure is None:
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
            c,
            evaluation_id=admitted.admission.evaluation_id,
            claim_id=claim_id,
            completed_at=admitted_at + timedelta(seconds=1),
            response_json=body,
            failure_code=failure,
        )
    return admitted.admission


def command(admission, **changes):
    values = dict(
        operation_id=str(uuid4()),
        evaluation_id=admission.evaluation_id,
        target=admission.assessment.target_anchor,
        settings=Settings(),
        occurred_at=NOW + timedelta(seconds=30),
    )
    values.update(changes)
    return app.J1ApplicationCommand.from_settings(**values)


def handoff(c, admission):
    a = admission.assessment
    before = (
        a.context.context.state
        if a.context
        else RevisionState(a.target_anchor, None, a.admission.counters, None)
    )
    absent = (
        app.ContextObservation(
            app.ObservationSupport.SUPPORTED, a.context.event_id, a.context.context
        )
        if a.context
        else app.ContextObservation(app.ObservationSupport.ABSENT)
    )
    after, after_context, issued = before, absent, None
    if a.context and a.context.context.mode is ContextMode.NO_EMPLOYEE_ACTION:
        issued = str(uuid4())
        after = replace(
            before,
            anchor=replace(
                before.anchor, state_version=before.anchor.state_version + 1
            ),
            reason_code="REVISION_ADMITTED_PENDING_EVALUATION",
        )
        after_context = app.ContextObservation(
            app.ObservationSupport.SUPPORTED,
            issued,
            RevisionContext(
                after,
                ContextMode.AWAITING_EVALUATION,
                None,
                None,
                absent.event_id,
                issued,
            ),
        )
    financial = app.FinancialObservation(app.ObservationSupport.SUPPORTED, a.allowance)
    return app.J1ApplicationRecord(
        command(admission),
        app.ApplicationOutcome.HANDOFF,
        "J1_MATCHING_COVERED_CATEGORY",
        before,
        after,
        absent,
        after_context,
        history._discover_candidates(c, target=a.target_anchor),
        app.J1ApplicationAssessment(
            a.target_anchor,
            app.AssessmentOutcome.READY,
            None,
            ExecutionProvenanceStatus.CAPTURED,
            financial,
            a.admission.event_id,
        ),
        PolicyRecommendation(
            PolicyAction.CONTINUE_TO_J2, PolicyReason.J1_MATCHING_COVERED_CATEGORY
        ),
        recorded_handoff_anchor=after.anchor,
        issued_context_event_id=issued,
        prior_semantic_decision_event_id=a.context.context.last_semantic_decision_event_id
        if a.context
        else None,
    )


def lifecycle(c, admission, reason, *, failure=None):
    base = handoff(c, admission)
    context_id = str(uuid4())
    terminal = reason == PolicyReason.J1_OTHER
    correction = reason in (
        PolicyReason.J1_UNRELIABLE,
        PolicyReason.J1_INSUFFICIENT_INFORMATION,
        PolicyReason.J1_MIXED_ITEMS,
        PolicyReason.J1_CATEGORY_MISMATCH,
    )
    status = (
        "POLICY_RESTRICTION"
        if terminal
        else "NEED_INFO"
        if correction
        else "HUMAN_REVIEW"
    )
    after = replace(
        base.before,
        anchor=replace(
            base.before.anchor,
            status=status,
            state_version=base.before.anchor.state_version + 1,
        ),
        reason_code="TECHNICAL_FAILURE" if failure else reason.value,
    )
    if terminal:
        return replace(
            base,
            outcome=app.ApplicationOutcome.APPLIED,
            reason=reason.value,
            after=after,
            recommendation=PolicyRecommendation(
                PolicyAction.RECOMMEND_POLICY_RESTRICTION, reason
            ),
            recorded_handoff_anchor=None,
            terminal_decision_event_id=base.command.operation_id,
            issued_context_event_id=None,
            context_after=app.ContextObservation(app.ObservationSupport.ABSENT),
            retired_context_event_id=base.context_before.event_id,
        )
    obligation = None
    if correction:
        request_reason = RequestReason(reason.value)
        fields = {
            "invoice_item_name": "Running shoes",
            "reimbursement_category": "WELLNESS",
        }
        if reason is PolicyReason.J1_MIXED_ITEMS:
            fields["invoice_item_amount"] = "1200"
        from expense_approval.revision_context import _REQUEST_ACTIONS

        obligation = ResponseObligation(
            context_id,
            _REQUEST_ACTIONS[request_reason],
            request_reason,
            context_id,
            after.anchor,
            tuple(fields.items()),
            None,
            None,
            None,
        )
    context = RevisionContext(
        after,
        ContextMode.OPEN_EMPLOYEE_ACTION
        if correction
        else ContextMode.NO_EMPLOYEE_ACTION,
        obligation,
        None,
        base.context_before.event_id,
        base.prior_semantic_decision_event_id if failure else context_id,
    )
    actions = {
        PolicyReason.J1_UNRELIABLE: PolicyAction.REQUEST_ITEM_NAME_CORRECTION,
        PolicyReason.J1_INSUFFICIENT_INFORMATION: PolicyAction.REQUEST_ITEM_NAME_CORRECTION,
        PolicyReason.J1_MIXED_ITEMS: PolicyAction.REQUEST_SINGLE_ITEM_CORRECTION,
        PolicyReason.J1_CATEGORY_MISMATCH: PolicyAction.REQUEST_CATEGORY_CORRECTION,
    }
    return replace(
        base,
        outcome=app.ApplicationOutcome.APPLIED,
        reason=after.reason_code,
        after=after,
        context_after=app.ContextObservation(
            app.ObservationSupport.SUPPORTED, context_id, context
        ),
        recommendation=None
        if failure
        else PolicyRecommendation(
            actions.get(reason, PolicyAction.REFER_TO_BENEFITS), reason
        ),
        failure=failure,
        issued_context_event_id=context_id,
        recorded_handoff_anchor=None,
    )


def save(c, value, *, outer=None):
    """Direct receipt/context fixtures stand in for later authorized writers."""
    if value.issued_context_event_id:
        ctx = value.context_after.context
        c.execute(
            """INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                value.issued_context_event_id,
                value.command.target.claim_id,
                value.command.occurred_at.isoformat(),
                "CLAIM_ADMISSION_CONTEXT_ESTABLISHED",
                ctx.state.anchor.evidence_version,
                ctx.state.anchor.revision_id,
                value.command.evaluation_id,
                value.before.anchor.status,
                value.after.anchor.status,
                json.dumps({"context_after": document(ctx)}),
            ),
        )
    values = [
        value.command.operation_id,
        value.command.target.claim_id,
        value.command.occurred_at.isoformat(),
        history.APPLICATION_EVENT,
        value.command.target.evidence_version,
        value.command.target.revision_id,
        value.command.evaluation_id,
        value.before.anchor.status,
        value.after.anchor.status,
        app.encode_j1_application(value),
    ]
    if outer:
        for index, replacement in outer.items():
            values[index] = replacement
    c.execute(
        """INSERT INTO claim_events(event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,details_json) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        values,
    )


def test_command_normalization_secrets_and_no_lifecycle_api(connection):
    source = captured(connection)
    first = command(source)
    equivalent = app.J1ApplicationCommand.from_settings(
        operation_id=first.operation_id,
        evaluation_id=first.evaluation_id,
        target=first.target,
        settings=Settings(openrouter_api_key="different"),
        occurred_at=first.occurred_at.astimezone(
            timezone(timedelta(hours=5, minutes=30))
        ),
    )
    assert first == equivalent
    assert first.occurred_at.tzinfo is timezone.utc
    assert not hasattr(app, "apply_j1_outcome")
    with pytest.raises(FrozenInstanceError):
        first.evaluation_id = "changed"
    assert "different" not in repr(first)


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", "bad"),
        ("min_confidence", True),
        ("min_probability_margin", Fraction(1, 3)),
        ("occurred_at", NOW.replace(tzinfo=None)),
        ("evaluation_id", ""),
    ],
)
def test_invalid_command_contract(connection, field, value):
    with pytest.raises((TypeError, ValueError)):
        replace(command(captured(connection)), **{field: value})


@pytest.mark.parametrize("outcome", ["within", "deficit", "uncapped"])
def test_financial_supported_outcomes_do_not_grant_processing(connection, outcome):
    from expense_approval.claim_input import ReimbursementCategory as Category

    source = captured(connection)
    assessment = source.assessment.allowance
    if outcome == "deficit":
        assessment = assess_allowance(
            Category.WELLNESS,
            source.evidence.invoice_date,
            source.evidence.requested_reimbursement,
            Decimal("30000"),
        )
    elif outcome == "uncapped":
        assessment = assess_allowance(
            Category.BUSINESS_HOTEL,
            source.evidence.invoice_date,
            source.evidence.requested_reimbursement,
            None,
        )
    observed = app.FinancialObservation(app.ObservationSupport.SUPPORTED, assessment)
    assert observed.assessment == assessment
    assert not hasattr(observed, "processable")


@pytest.mark.parametrize("support", list(app.ObservationSupport))
def test_financial_presence_invariants(connection, support):
    assessment = captured(connection).assessment.allowance
    if support is app.ObservationSupport.SUPPORTED:
        with pytest.raises((TypeError, ValueError)):
            app.FinancialObservation(support)
    else:
        with pytest.raises(ValueError):
            app.FinancialObservation(support, assessment)
    if support in (
        app.ObservationSupport.UNSUPPORTED,
        app.ObservationSupport.NOT_ASSESSED,
    ):
        assert app.FinancialObservation(support).assessment is None


def test_handoff_replay_and_wrapper_contract(connection):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        before = snapshot(connection)
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )
        assert history._replay_application(
            connection, value.command
        ) == app.J1ApplicationResult(value, True, None)
        assert (
            app.J1ApplicationResult(value, False, value.after.anchor).next_step_anchor
            == value.after.anchor
        )
        with pytest.raises(ValueError):
            app.J1ApplicationResult(value, True, value.after.anchor)
        with pytest.raises(ValueError):
            app.J1ApplicationResult(value, False, None)
        assert snapshot(connection) == before
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (value.command.target.claim_id,),
        )
        assert history._replay_application(connection, value.command).record == value


@pytest.mark.parametrize(
    "field", ["evaluation_id", "occurred_at", "min_confidence", "target"]
)
def test_conflicting_identity_after_historical_validation(connection, field):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        changes = {
            "evaluation_id": "other",
            "occurred_at": NOW + timedelta(seconds=99),
            "min_confidence": Fraction(4, 5),
            "target": replace(value.command.target, state_version=2),
        }
        with pytest.raises(app.J1ApplicationConflict):
            history._replay_application(
                connection, replace(value.command, **{field: changes[field]})
            )


@pytest.mark.parametrize(
    "label,reliable,reason",
    [
        ("WELLNESS", False, PolicyReason.J1_UNRELIABLE),
        ("INSUFFICIENT_INFORMATION", True, PolicyReason.J1_INSUFFICIENT_INFORMATION),
        ("MIXED_ITEMS", True, PolicyReason.J1_MIXED_ITEMS),
        ("SMARTPHONE", True, PolicyReason.J1_CATEGORY_MISMATCH),
        ("OTHER", True, PolicyReason.J1_OTHER),
    ],
)
def test_lifecycle_records_are_historical_values_only(
    connection, label, reliable, reason
):
    source = captured(connection, label=label, reliable=reliable)
    with write_transaction(connection):
        value = lifecycle(connection, source, reason)
        assert app.decode_j1_application(app.encode_j1_application(value)) == value
        save(connection, value)
        before = snapshot(connection)
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )
        assert snapshot(connection) == before
        assert (
            anchor(connection, source.assessment.target_anchor.claim_id)
            == source.assessment.target_anchor
        )


@pytest.mark.parametrize(
    "failure",
    [
        app.J1ApplicationFailure("RECORDED_FAILURE", code)
        for code in (
            "TIMEOUT",
            "CONNECTION_ERROR",
            "PROVIDER_ERROR",
            "INVALID_RESPONSE",
            "REMOTE_OUTCOME_UNKNOWN",
        )
    ],
)
def test_failure_records_preserve_exact_capture_classification(connection, failure):
    source = captured(connection, failure=failure.reason)
    with write_transaction(connection):
        value = lifecycle(connection, source, None, failure=failure)
        save(connection, value)
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )


def test_negative_outcomes_and_canonical_links(connection):
    source = captured(connection)
    with write_transaction(connection):
        original = handoff(connection, source)
        save(connection, original)
        negative = replace(
            original,
            command=replace(original.command, operation_id=str(uuid4())),
            outcome=app.ApplicationOutcome.ALREADY_RECORDED,
            reason="EVALUATION_ALREADY_HANDLED",
            selection=None,
            assessment=None,
            recommendation=None,
            recorded_handoff_anchor=None,
            canonical_operation_id=original.command.operation_id,
        )
        save(connection, negative)
        assert (
            app.read_j1_application(
                connection, operation_id=negative.command.operation_id
            )
            == negative
        )
        assert (
            history._replay_application(connection, negative.command).next_step_anchor
            is None
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "handoff",
        "canonical",
        "state",
        "count",
        "assessment",
        "selection",
        "recommendation",
        "context",
        "terminal",
    ],
)
def test_closed_positive_record_fields(connection, mutation):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        changes = {
            "handoff": {"recorded_handoff_anchor": None},
            "canonical": {"canonical_operation_id": str(uuid4())},
            "state": {
                "after": replace(
                    value.after, anchor=replace(value.after.anchor, state_version=2)
                )
            },
            "count": {
                "after": replace(value.after, counters=RevisionCounters(1, 0, 0, 0))
            },
            "assessment": {"assessment": None},
            "selection": {"selection": None},
            "recommendation": {"recommendation": None},
            "context": {
                "context_before": app.ContextObservation(
                    app.ObservationSupport.NOT_ASSESSED
                )
            },
            "terminal": {"terminal_decision_event_id": value.command.operation_id},
        }
        with pytest.raises((ValueError, TypeError)):
            replace(value, **changes[mutation])


@pytest.mark.parametrize(
    "mutation",
    [
        "extra",
        "missing",
        "tag",
        "bool-version",
        "fraction",
        "duplicate",
        "unknown-revision",
    ],
)
def test_closed_receipt_codec(connection, mutation):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        body = json.loads(app.encode_j1_application(value))
        fields = body["record"]["fields"]
        expected = app.MalformedJ1ApplicationHistory
        if mutation == "extra":
            fields["future"] = 1
        elif mutation == "missing":
            del fields["reason"]
        elif mutation == "tag":
            body["record"]["record"] = "FutureRecord"
        elif mutation == "bool-version":
            body["version"] = True
        elif mutation == "fraction":
            fields["command"]["fields"]["min_confidence"]["denominator"] = "00"
        elif mutation == "unknown-revision":
            body["version"] = 2
            expected = app.UnsupportedJ1ApplicationHistory
        encoded = json.dumps(body)
        if mutation == "duplicate":
            encoded = encoded.replace('"version": 1', '"version": 1, "version": 1', 1)
        with pytest.raises(expected):
            app.decode_j1_application(encoded)


def test_selection_includes_pending_legacy_and_opaque_without_fallback(connection):
    source = captured(connection)
    with write_transaction(connection):
        target = source.assessment.target_anchor
        request = build_semantic_request(
            connection, claim_id=target.claim_id, question_kind="J1"
        )
        legacy_record(
            connection,
            request,
            evaluation_id="new-pending",
            started_at=(NOW + timedelta(seconds=20)).isoformat(),
        )
        selected = history._discover_candidates(connection, target=target)
        assert selected.selected_evaluation_id == "new-pending"
        assert not selected.candidates[0].admission_present
        assert selected.candidates[0].completed_at is None
        connection.execute(
            "UPDATE evaluations SET input_snapshot_json=? WHERE evaluation_id='new-pending'",
            ('{"format":"opaque","version":999}',),
        )
        assert (
            history._discover_candidates(
                connection, target=target
            ).selected_evaluation_id
            == "new-pending"
        )


def test_ranking_ties_are_id_order_not_completion_order(connection):
    source = captured(connection)
    with write_transaction(connection):
        request = source.assessment.request
        for identifier in ("z", "a"):
            legacy_record(
                connection,
                request,
                evaluation_id=identifier,
                started_at=(NOW + timedelta(seconds=20)).isoformat(),
            )
        selected = history._discover_candidates(connection, target=request.anchor)
        assert [c.evaluation_id for c in selected.candidates[:2]] == ["a", "z"]


@pytest.mark.parametrize("damage", ["owner", "status", "time", "context"])
def test_receipt_to_outer_context_and_source_associations(connection, damage):
    source = captured(connection, label="MIXED_ITEMS")
    foreign_source = captured(connection) if damage == "owner" else None
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        if damage == "owner":
            # Retain valid SQL foreign keys while contradicting receipt ownership.
            other_target = foreign_source.assessment.target_anchor
            save(
                connection,
                value,
                outer={
                    1: other_target.claim_id,
                    4: other_target.evidence_version,
                    5: other_target.revision_id,
                    6: foreign_source.evaluation_id,
                },
            )
        elif damage == "status":
            save(connection, value, outer={8: "HUMAN_REVIEW"})
        elif damage == "time":
            save(connection, value, outer={2: NOW.isoformat()})
        else:
            save(connection, value)
            with corruption(connection):
                connection.execute(
                    "UPDATE claim_events SET evaluation_id=NULL WHERE event_id=?",
                    (value.issued_context_event_id,),
                )
        with pytest.raises(app.MalformedJ1ApplicationHistory):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def test_duplicate_acceptances_are_malformed_even_with_opaque_sibling(connection):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        save(
            connection,
            replace(value, command=replace(value.command, operation_id=str(uuid4()))),
        )
        save(
            connection,
            replace(value, command=replace(value.command, operation_id=str(uuid4()))),
            outer={9: '{"format":"j1-application-receipt","version":99}'},
        )
        with pytest.raises(app.MalformedJ1ApplicationHistory):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def test_core_has_no_recursive_history_dependencies(connection, monkeypatch):
    source = captured(connection, label="MIXED_ITEMS")
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        save(connection, value)

        def unreachable(*args, **kwargs):
            raise AssertionError("Core invoked full history")

        monkeypatch.setattr(history, "_context_history", unreachable)
        monkeypatch.setattr(history, "read_execution_provenance", unreachable)
        event = history._one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (value.command.operation_id,),
        )
        history._corroborate_receipt_core(connection, event, value)
        assert (
            history._discover_application_history(
                connection,
                claim_id=value.command.target.claim_id,
                evaluation_id=value.command.evaluation_id,
            ).canonical
            == value
        )


def test_pending_observation_remains_historical_after_completion(connection):
    source = captured(connection)
    with write_transaction(connection):
        request = source.assessment.request
        base = handoff(connection, source)
        identifier = legacy_record(
            connection,
            request,
            evaluation_id="pending",
            started_at=(NOW + timedelta(seconds=20)).isoformat(),
        )
        value = replace(
            base,
            outcome=app.ApplicationOutcome.SUPERSEDED,
            reason="ANOTHER_CANDIDATE_SELECTED",
            assessment=None,
            recommendation=None,
            recorded_handoff_anchor=None,
            selection=history._discover_candidates(connection, target=request.anchor),
        )
        save(connection, value)
        connection.execute(
            "UPDATE evaluations SET completed_at=?,response_json=? WHERE evaluation_id=?",
            ((NOW + timedelta(seconds=40)).isoformat(), response(request), identifier),
        )
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )


def test_unexpected_dependency_errors_propagate_without_writes(connection, monkeypatch):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        before = snapshot(connection)
        failure = RuntimeError("dependency")

        def explode(*args, **kwargs):
            raise failure

        monkeypatch.setattr(history, "read_execution_provenance", explode)
        with pytest.raises(RuntimeError) as error:
            app.read_j1_application(connection, operation_id=value.command.operation_id)
        assert error.value is failure and snapshot(connection) == before


def test_snapshot_required_and_caller_factory_preserved(connection):
    with pytest.raises(ValueError):
        history._discover_candidates(connection, target=object())
    source = captured(connection)
    with write_transaction(connection):
        factory = connection.row_factory
        history._discover_candidates(connection, target=source.assessment.target_anchor)
        assert connection.row_factory is factory and connection.in_transaction


@pytest.mark.parametrize("blocker", list(app.ApplicationBlocker))
def test_assessment_blocker_contracts(connection, blocker):
    source = captured(connection)
    status = {
        app.ApplicationBlocker.SOURCE_PENDING: ExecutionProvenanceStatus.ADMITTED_ONLY,
        app.ApplicationBlocker.SOURCE_UNPROVEN: ExecutionProvenanceStatus.ABSENT,
        app.ApplicationBlocker.SOURCE_UNSUPPORTED: ExecutionProvenanceStatus.UNSUPPORTED,
        app.ApplicationBlocker.COMPLETED_UNATTESTED: ExecutionProvenanceStatus.COMPLETED_UNATTESTED,
    }.get(blocker, ExecutionProvenanceStatus.CAPTURED)
    financial = app.FinancialObservation(
        app.ObservationSupport.UNSUPPORTED
        if blocker is app.ApplicationBlocker.FINANCIAL_EVIDENCE_UNSUPPORTED
        else app.ObservationSupport.NOT_ASSESSED
    )
    value = app.J1ApplicationAssessment(
        source.assessment.target_anchor,
        app.AssessmentOutcome.BLOCKED,
        blocker,
        status,
        financial,
        blocking_claim_id="another"
        if blocker is app.ApplicationBlocker.IDENTITY_BLOCKED
        else None,
    )
    assert value.blocker is blocker
    with pytest.raises((TypeError, ValueError)):
        replace(value, outcome=app.AssessmentOutcome.READY)


def test_blocked_and_stale_receipts_replay_historical_results(connection):
    source = captured(connection)
    with write_transaction(connection):
        base = handoff(connection, source)
        blocked = replace(
            base,
            command=replace(base.command, min_confidence=Fraction(4, 5)),
            outcome=app.ApplicationOutcome.BLOCKED,
            reason="THRESHOLDS_CHANGED",
            assessment=replace(
                base.assessment,
                outcome=app.AssessmentOutcome.BLOCKED,
                blocker=app.ApplicationBlocker.THRESHOLDS_CHANGED,
            ),
            recommendation=None,
            recorded_handoff_anchor=None,
        )
        save(connection, blocked)
        assert (
            history._replay_application(connection, blocked.command).record == blocked
        )
        observed = replace(
            base.before,
            anchor=replace(base.before.anchor, status="CANCELLED", state_version=2),
        )
        stale = replace(
            base,
            command=replace(base.command, operation_id=str(uuid4())),
            outcome=app.ApplicationOutcome.STALE,
            reason="CURRENT_ANCHOR_CHANGED",
            before=observed,
            after=observed,
            selection=None,
            assessment=None,
            recommendation=None,
            recorded_handoff_anchor=None,
        )
        save(connection, stale)
        assert history._replay_application(connection, stale.command).record == stale
        with pytest.raises(ValueError):
            replace(stale, recommendation=base.recommendation)


def test_unknown_receipt_blocks_without_becoming_a_missing_record(connection):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(
            connection,
            value,
            outer={9: '{"format":"j1-application-receipt","version":99}'},
        )
        with pytest.raises(app.UnsupportedJ1ApplicationHistory):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def test_known_semantic_contradiction_precedes_opaque_receipt(connection):
    source = captured(connection)
    with write_transaction(connection):
        # Value-consistent restriction contradicts the supported matching capture.
        wrong = lifecycle(connection, source, PolicyReason.J1_OTHER)
        save(connection, wrong)
        opaque = handoff(connection, source)
        save(
            connection,
            opaque,
            outer={9: '{"format":"j1-application-receipt","version":99}'},
        )
        with pytest.raises(app.MalformedJ1ApplicationHistory, match="recommendation"):
            app.read_j1_application(connection, operation_id=wrong.command.operation_id)


def test_controlled_interpretation_failure_retains_exact_kind_reason(connection):
    from expense_approval.semantic_responses import (
        InterpretedChoice,
        ResponseInterpretationError,
    )

    source = captured(connection, body="{}")
    with write_transaction(connection):
        with pytest.raises(ResponseInterpretationError) as error:
            InterpretedChoice(
                request=source.assessment.request,
                response_json="{}",
                min_confidence=source.assessment.min_confidence,
                min_probability_margin=source.assessment.min_probability_margin,
            )
        failure = app.J1ApplicationFailure(error.value.kind, error.value.reason)
        value = lifecycle(connection, source, None, failure=failure)
        save(connection, value)
        assert (
            app.read_j1_application(
                connection, operation_id=value.command.operation_id
            ).failure
            == failure
        )


@pytest.mark.parametrize(
    "reason,counter",
    [
        (PolicyReason.J1_UNCERTAIN_LIMIT_REACHED, "uncertain_item_corrections"),
        (PolicyReason.J1_RELIABLE_ITEM_LIMIT_REACHED, "reliable_item_corrections"),
        (PolicyReason.J1_CATEGORY_LIMIT_REACHED, "category_corrections"),
    ],
)
def test_exhausted_counter_referral_values_preserve_counts(connection, reason, counter):
    from test_revision_context import ACTIONS
    from test_revision_response_admission import attempt, seed_counts

    request_reason = {
        "uncertain_item_corrections": RequestReason.J1_UNRELIABLE,
        "reliable_item_corrections": RequestReason.J1_MIXED_ITEMS,
        "category_corrections": RequestReason.J1_CATEGORY_MISMATCH,
    }[counter]
    counts = RevisionCounters(0, 0, 1 if counter == "category_corrections" else 0, 0)
    event, context = seed_counts(connection, request_reason, counts)
    with write_transaction(connection):
        accepted = attempt(connection, event, context, action=ACTIONS[request_reason])
    source = captured(
        connection,
        existing_claim_id=accepted.claim_id,
        label="SMARTPHONE"
        if counter == "category_corrections"
        else "MIXED_ITEMS"
        if counter == "reliable_item_corrections"
        else "WELLNESS",
        reliable=counter != "uncertain_item_corrections",
    )
    with write_transaction(connection):
        value = lifecycle(connection, source, reason)
        save(connection, value)
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )
        assert getattr(value.after.counters, counter) == (
            2 if counter == "category_corrections" else 1
        )


def test_future_metadata_does_not_extend_v1_wire_grammar(connection, monkeypatch):
    import dataclasses

    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        encoded = app.encode_j1_application(value)

        def no_reflection(*args, **kwargs):
            raise AssertionError("V1 grammar followed reflection")

        monkeypatch.setattr(dataclasses, "fields", no_reflection)
        monkeypatch.setattr(
            app.J1ApplicationRecord, "future_attribute", "ignored", raising=False
        )
        original_name = app.J1ApplicationRecord.__name__
        try:
            app.J1ApplicationRecord.__name__ = "FutureName"
            assert app.encode_j1_application(value) == encoded
            assert app.decode_j1_application(encoded) == value
        finally:
            app.J1ApplicationRecord.__name__ = original_name


def test_absent_and_unrelated_operation_ids(connection):
    source = captured(connection)
    with write_transaction(connection):
        with pytest.raises(LookupError):
            app.read_j1_application(connection, operation_id=str(uuid4()))
        with pytest.raises(app.J1ApplicationConflict):
            app.read_j1_application(
                connection, operation_id=source.assessment.admission.event_id
            )


def test_candidates_outside_exact_anchor_are_excluded(connection):
    source = captured(connection)
    other = captured(connection)
    with write_transaction(connection):
        request = source.assessment.request
        legacy_record(
            connection,
            request,
            evaluation_id="later-state",
            expected_state_version=2,
            input_snapshot_json='{"format":"unsupported"}',
        )
        selection = history._discover_candidates(connection, target=request.anchor)
        assert [item.evaluation_id for item in selection.candidates] == [
            source.evaluation_id
        ]
        assert other.evaluation_id not in {
            item.evaluation_id for item in selection.candidates
        }


def test_claimed_creation_and_completion_facts_are_corroborated(connection):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        observed = value.selection.candidates[0]
        wrong = replace(observed, model_version="another-profile")
        selection = replace(value.selection, candidates=(wrong,))
        save(connection, replace(value, selection=selection))
        with pytest.raises(app.MalformedJ1ApplicationHistory, match="creation facts"):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def test_recovery_record_core_and_history_without_installing_origin_guard(connection):
    source = captured(connection, failure="TIMEOUT")
    with write_transaction(connection):
        failure = lifecycle(
            connection,
            source,
            None,
            failure=app.J1ApplicationFailure("RECORDED_FAILURE", "TIMEOUT"),
        )
        failure = replace(
            failure,
            command=replace(failure.command, occurred_at=NOW + timedelta(seconds=20)),
        )
        save(connection, failure)
        # Fixture-only state transition. Slice 1 has no lifecycle writer.
        connection.execute(
            "UPDATE claims SET status='HUMAN_REVIEW',reason_code='TECHNICAL_FAILURE',state_version=2 WHERE claim_id=?",
            (source.assessment.target_anchor.claim_id,),
        )
    retry = captured(
        connection,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        retry_evaluation_id=source.evaluation_id,
        admitted_at=NOW + timedelta(seconds=25),
    )
    with write_transaction(connection):
        value = handoff(connection, retry)
        save(connection, value)
        assert value.before.anchor.state_version + 1 == value.after.anchor.state_version
        assert value.context_after.context.consumption is None
        assert (
            app.read_j1_application(connection, operation_id=value.command.operation_id)
            == value
        )
        for changes in (
            {"issued_context_event_id": None},
            {"recorded_handoff_anchor": value.before.anchor},
            {"prior_semantic_decision_event_id": "invented"},
        ):
            with pytest.raises(ValueError):
                replace(value, **changes)


def test_known_financial_contradiction_precedes_unsupported_execution_document(
    connection,
):
    from expense_approval.claim_input import ReimbursementCategory

    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        wrong = assess_allowance(
            ReimbursementCategory.SMARTPHONE,
            source.evidence.invoice_date,
            source.evidence.requested_reimbursement,
            Decimal("0"),
        )
        value = replace(
            value,
            assessment=replace(
                value.assessment,
                financial=app.FinancialObservation(
                    app.ObservationSupport.SUPPORTED, wrong
                ),
            ),
        )
        save(connection, value)
        with corruption(connection):
            raw = history._one(
                connection,
                "SELECT admission_json FROM semantic_execution_admissions WHERE evaluation_id=?",
                (source.evaluation_id,),
            )[0]
            body = json.loads(raw)
            body["version"] = 99
            connection.execute(
                "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id=?",
                (json.dumps(body), source.evaluation_id),
            )
        with pytest.raises(app.MalformedJ1ApplicationHistory):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


@pytest.mark.parametrize("contradiction", [False, True])
def test_unsupported_context_cannot_hide_independent_wrong_owner(
    connection, contradiction
):
    source = captured(connection, label="MIXED_ITEMS")
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        save(connection, value)
        with corruption(connection):
            raw = history._one(
                connection,
                "SELECT details_json FROM claim_events WHERE event_id=?",
                (value.issued_context_event_id,),
            )[0]
            body = json.loads(raw)
            body["context_after"]["version"] = 99
            connection.execute(
                "UPDATE claim_events SET details_json=?,evaluation_id=? WHERE event_id=?",
                (
                    json.dumps(body),
                    None if contradiction else source.evaluation_id,
                    value.issued_context_event_id,
                ),
            )
        expected = (
            app.MalformedJ1ApplicationHistory
            if contradiction
            else app.UnsupportedJ1ApplicationHistory
        )
        with pytest.raises(expected):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def test_contradictory_context_predecessor_is_an_integrity_failure(connection):
    source = captured(connection, label="MIXED_ITEMS")
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        save(connection, value)
        with corruption(connection):
            raw = history._one(
                connection,
                "SELECT details_json FROM claim_events WHERE event_id=?",
                (value.issued_context_event_id,),
            )[0]
            body = json.loads(raw)
            body["context_after"]["previous_context_event_id"] = "missing-predecessor"
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(body), value.issued_context_event_id),
            )
        with pytest.raises(app.MalformedJ1ApplicationHistory):
            app.read_j1_application(connection, operation_id=value.command.operation_id)


def duplicate_observation(value, canonical_id, *, occurred_at=None):
    return replace(
        value,
        command=replace(
            value.command,
            operation_id=str(uuid4()),
            occurred_at=occurred_at or value.command.occurred_at,
        ),
        outcome=app.ApplicationOutcome.ALREADY_RECORDED,
        reason="EVALUATION_ALREADY_HANDLED",
        selection=None,
        assessment=None,
        recommendation=None,
        recorded_handoff_anchor=None,
        canonical_operation_id=canonical_id,
    )


def opaque_sibling(connection, value):
    sibling = replace(value, command=replace(value.command, operation_id=str(uuid4())))
    save(
        connection,
        sibling,
        outer={9: '{"format":"j1-application-receipt","version":99}'},
    )


@pytest.mark.parametrize(
    "canonical_kind",
    [
        "missing",
        "wrong-family",
        "opaque-wrong-family",
        "wrong-owner",
        "opaque-wrong-owner",
        "opaque-future-time",
        "unsupported",
    ],
)
def test_canonical_reference_is_resolved_independently_of_opaque_siblings(
    connection, canonical_kind
):
    source = captured(connection)
    other = captured(connection) if "owner" in canonical_kind else None
    with write_transaction(connection):
        value = handoff(connection, source)
        canonical_id = str(uuid4())
        opaque_sibling(connection, value)
        if canonical_kind != "missing":
            canonical = handoff(connection, other) if other else value
            canonical = replace(
                canonical, command=replace(canonical.command, operation_id=canonical_id)
            )
            outer = {}
            if "family" in canonical_kind:
                outer[3] = "UNRELATED_EVENT"
            if canonical_kind.startswith("opaque") or canonical_kind == "unsupported":
                outer[9] = '{"format":"j1-application-receipt","version":99}'
            if canonical_kind == "opaque-future-time":
                outer[2] = (
                    value.command.occurred_at + timedelta(seconds=1)
                ).isoformat()
            save(connection, canonical, outer=outer)
        duplicate = duplicate_observation(value, canonical_id)
        save(connection, duplicate)
        expected = (
            app.UnsupportedJ1ApplicationHistory
            if canonical_kind == "unsupported"
            else app.MalformedJ1ApplicationHistory
        )
        with pytest.raises(expected):
            history._discover_application_history(
                connection,
                claim_id=source.assessment.target_anchor.claim_id,
                evaluation_id=source.evaluation_id,
            )
        with pytest.raises(expected):
            app.read_j1_application(
                connection, operation_id=duplicate.command.operation_id
            )


@pytest.mark.parametrize("damage", [None, "admission-time", "selected-kind"])
def test_non_j1_exclusion_corroborates_admission_without_reading_response(
    connection, damage
):
    source = captured(connection)
    with write_transaction(connection):
        admitted = admit_semantic_execution(
            connection,
            evaluation_id="excluded-j2",
            evaluation_run_id="run",
            target=source.assessment.target_anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=20),
        )
        capture_semantic_completion(
            connection,
            evaluation_id="excluded-j2",
            claim_id=source.assessment.target_anchor.claim_id,
            completed_at=NOW + timedelta(seconds=21),
            response_json="{}",
            failure_code=None,
        )
        with corruption(connection):
            # Valid SQLite JSON but invalid transport response. It is irrelevant
            # to exclusion by kind and must not be parsed by J1 arbitration.
            connection.execute(
                "UPDATE evaluations SET response_json=? WHERE evaluation_id='excluded-j2'",
                ('{"duplicate":1,"duplicate":2}',),
            )
            if damage == "admission-time":
                connection.execute(
                    "UPDATE semantic_execution_admissions SET admitted_at=? WHERE evaluation_id='excluded-j2'",
                    ((NOW + timedelta(seconds=19)).isoformat(),),
                )
            elif damage == "selected-kind":
                connection.execute(
                    "UPDATE semantic_execution_admissions SET selected_j1_evaluation_id=NULL WHERE evaluation_id='excluded-j2'"
                )
            if damage is not None:
                connection.execute(
                    "UPDATE semantic_execution_admissions SET admission_json=? WHERE evaluation_id='excluded-j2'",
                    ('{"format":"unknown","version":99}',),
                )
        assert admitted.admission.selected_j1_evaluation_id == source.evaluation_id
        if damage is not None:
            with pytest.raises(app.MalformedJ1ApplicationHistory):
                history._discover_candidates(
                    connection, target=source.assessment.target_anchor
                )
        else:
            selected = history._discover_candidates(
                connection, target=source.assessment.target_anchor
            )
            assert [candidate.evaluation_id for candidate in selected.candidates] == [
                source.evaluation_id
            ]


@pytest.mark.parametrize(
    "outcome", [app.ApplicationOutcome.STALE, app.ApplicationOutcome.ALREADY_RECORDED]
)
@pytest.mark.parametrize("opaque", [False, True])
def test_audit_outcomes_cannot_precede_source_start(connection, outcome, opaque):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        if outcome is app.ApplicationOutcome.STALE:
            observed = replace(
                value.before,
                anchor=replace(
                    value.before.anchor, status="CANCELLED", state_version=2
                ),
            )
            audit = replace(
                value,
                command=replace(value.command, occurred_at=NOW + timedelta(seconds=5)),
                outcome=outcome,
                reason="CURRENT_ANCHOR_CHANGED",
                before=observed,
                after=observed,
                selection=None,
                assessment=None,
                recommendation=None,
                recorded_handoff_anchor=None,
            )
        else:
            save(connection, value)
            audit = duplicate_observation(
                value,
                value.command.operation_id,
                occurred_at=NOW + timedelta(seconds=5),
            )
        if opaque:
            opaque_sibling(connection, value)
        save(connection, audit)
        event = history._one(
            connection,
            "SELECT * FROM claim_events WHERE event_id=?",
            (audit.command.operation_id,),
        )
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="source start/admission"
        ):
            history._corroborate_receipt_core(connection, event, audit)
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="source start/admission"
        ):
            app.read_j1_application(connection, operation_id=audit.command.operation_id)


@pytest.mark.parametrize("admitted", [False, True])
def test_audit_pending_source_start_equality_survives_later_completion(
    connection, admitted
):
    initial = admit(connection)
    with write_transaction(connection):
        target = anchor(connection, initial.claim_id)
        request = build_semantic_request(
            connection, claim_id=initial.claim_id, question_kind="J1"
        )
        start = NOW + timedelta(seconds=10)
        if admitted:
            admit_semantic_execution(
                connection,
                evaluation_id="pending-audit",
                evaluation_run_id="run",
                target=target,
                question_kind="J1",
                settings=Settings(),
                admitted_at=start,
            )
        else:
            legacy_record(
                connection,
                request,
                evaluation_id="pending-audit",
                started_at=start.isoformat(),
            )
        command_value = app.J1ApplicationCommand.from_settings(
            operation_id=str(uuid4()),
            evaluation_id="pending-audit",
            target=target,
            settings=Settings(),
            occurred_at=start,
        )
        observed = RevisionState(
            replace(target, status="CANCELLED", state_version=2),
            "CANCELLED",
            RevisionCounters(0, 0, 0, 0),
            None,
        )
        context = app.ContextObservation(app.ObservationSupport.NOT_ASSESSED)
        audit = app.J1ApplicationRecord(
            command_value,
            app.ApplicationOutcome.STALE,
            "CURRENT_ANCHOR_CHANGED",
            observed,
            observed,
            context,
            context,
        )
        save(connection, audit)
        assert (
            app.read_j1_application(connection, operation_id=command_value.operation_id)
            == audit
        )
        if admitted:
            capture_semantic_completion(
                connection,
                evaluation_id="pending-audit",
                claim_id=initial.claim_id,
                completed_at=start + timedelta(seconds=40),
                response_json=response(request),
                failure_code=None,
            )
        else:
            from expense_approval.evaluation_store import complete_evaluation

            complete_evaluation(
                connection,
                evaluation_id="pending-audit",
                claim_id=initial.claim_id,
                completed_at=start + timedelta(seconds=40),
                response_json=response(request),
                failure_code=None,
            )
        assert history._replay_application(connection, command_value).record == audit


@pytest.mark.parametrize("exception_type", [TypeError, ValueError, KeyError])
@pytest.mark.parametrize(
    "dependency", ["_rows", "_candidate", "_validate_stored_evaluation", "_object"]
)
def test_candidate_dependency_validation_named_failures_propagate_unchanged(
    connection, monkeypatch, exception_type, dependency
):
    source = captured(connection)
    with write_transaction(connection):
        before = snapshot(connection)
        failure = exception_type("unexpected candidate dependency failure")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(history, dependency, fail)
        with pytest.raises(exception_type) as error:
            history._discover_candidates(
                connection, target=source.assessment.target_anchor
            )
        assert error.value is failure and snapshot(connection) == before


@pytest.mark.parametrize("exception_type", [TypeError, ValueError, KeyError])
@pytest.mark.parametrize(
    "dependency", ["_rows", "_decode_receipt", "_corroborate_receipt_core", "_object"]
)
def test_inventory_dependency_validation_named_failures_propagate_unchanged(
    connection, monkeypatch, exception_type, dependency
):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        failure = exception_type("unexpected inventory dependency failure")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(history, dependency, fail)
        with pytest.raises(exception_type) as error:
            history._discover_application_history(
                connection,
                claim_id=value.command.target.claim_id,
                evaluation_id=value.command.evaluation_id,
            )
        assert error.value is failure


@pytest.mark.parametrize("exception_type", [TypeError, ValueError, KeyError])
@pytest.mark.parametrize(
    "dependency", ["_context_history", "read_execution_provenance"]
)
def test_full_history_dependency_failures_precede_opaque_siblings_unchanged(
    connection, monkeypatch, exception_type, dependency
):
    source = captured(connection, label="MIXED_ITEMS")
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        save(connection, value)
        # The sibling is opaque but does not duplicate a context event.
        opaque = replace(
            handoff(connection, source),
            command=replace(value.command, operation_id=str(uuid4())),
        )
        opaque_sibling(connection, opaque)
        failure = exception_type("unexpected full-history dependency failure")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(history, dependency, fail)
        with pytest.raises(exception_type) as error:
            app.read_j1_application(connection, operation_id=value.command.operation_id)
        assert error.value is failure


@pytest.mark.parametrize(
    "dependency", ["_candidate", "_decode_receipt", "_context_history"]
)
def test_established_dependency_integrity_exception_identity_is_preserved(
    connection, monkeypatch, dependency
):
    from expense_approval.evaluation_store import MalformedEvaluationRecord
    from expense_approval.revision_context import MalformedAdmissionContext
    from expense_approval.semantic_execution import MalformedExecutionProvenance

    exception_type = {
        "_candidate": MalformedEvaluationRecord,
        "_decode_receipt": MalformedExecutionProvenance,
        "_context_history": MalformedAdmissionContext,
    }[dependency]
    source = captured(connection, label="MIXED_ITEMS")
    with write_transaction(connection):
        value = lifecycle(connection, source, PolicyReason.J1_MIXED_ITEMS)
        save(connection, value)
        failure = exception_type("known dependency integrity failure")

        def fail(*args, **kwargs):
            raise failure

        monkeypatch.setattr(history, dependency, fail)
        with pytest.raises(exception_type) as error:
            if dependency == "_candidate":
                history._discover_candidates(connection, target=value.command.target)
            else:
                app.read_j1_application(
                    connection, operation_id=value.command.operation_id
                )
        assert error.value is failure


@pytest.mark.parametrize("text", ['{"key":1,"key":2}', "[]", '{"key":NaN}', "{invalid"])
def test_identifiable_application_json_parse_errors_remain_integrity_errors(text):
    with pytest.raises(app.MalformedJ1ApplicationHistory):
        history._object(text)


def test_identifiable_request_shape_error_precedes_opaque_history(connection):
    source = captured(connection)
    with write_transaction(connection):
        value = handoff(connection, source)
        save(connection, value)
        opaque_sibling(connection, value)
        with corruption(connection):
            data = json.loads(source.assessment.request.input_snapshot_json)
            del data["request"]
            connection.execute(
                "UPDATE evaluations SET input_snapshot_json=? WHERE evaluation_id=?",
                (json.dumps(data), source.evaluation_id),
            )
        with pytest.raises(
            app.MalformedJ1ApplicationHistory, match="request associations"
        ):
            app.read_j1_application(connection, operation_id=value.command.operation_id)
