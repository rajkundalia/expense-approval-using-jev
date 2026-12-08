"""Required provenance, negative gates and observation limits of schema v2."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from test_execution_provenance import corruption
from test_j1_application import captured as captured_j1
from test_j1_application_execution import consume
from test_j2_application import apply, captured
from test_j2_application import connection as _connection_fixture
from test_revision_context import NOW
from test_semantic_prerequisite_retry import response

from expense_approval import _j2_application_history as history
from expense_approval import j2_application as app
from expense_approval._application_origin import _EXECUTIONS, _FRAMES
from expense_approval._j2_clarification import CATALOG_REVISION, QUESTIONS
from expense_approval.database import write_transaction
from expense_approval.evaluation_store import create_evaluation
from expense_approval.revision_context import (
    MalformedAdmissionContext,
    read_active_revision_context,
)
from expense_approval.semantic_execution import (
    admit_semantic_execution,
    capture_semantic_completion,
)
from expense_approval.settings import Settings

connection = _connection_fixture


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("malformed", [False, True])
def test_required_financial_evidence_never_fabricates_totals(
    connection, failure, malformed
):
    from expense_approval.j1_application import MalformedJ1ApplicationHistory

    source = captured(connection, failure="TIMEOUT" if failure else None)
    other = consume(connection)
    with write_transaction(connection):
        connection.execute("PRAGMA ignore_check_constraints=ON")
        with corruption(connection):
            connection.execute(
                "UPDATE claim_revisions SET requested_reimbursement=NULL WHERE revision_id=?",
                (other.revision_id,),
            )
            if malformed:
                connection.execute(
                    "UPDATE claim_revisions SET invoice_item_amount='0' WHERE revision_id=?",
                    (other.revision_id,),
                )
        connection.execute("PRAGMA ignore_check_constraints=OFF")
        if malformed:
            with pytest.raises(MalformedJ1ApplicationHistory):
                apply(connection, source)
        else:
            result = apply(connection, source)
            assert result.record.reason == "FINANCIAL_EVIDENCE_UNSUPPORTED"
            assert (
                result.record.assessment.financial.support
                is app.ObservationSupport.UNSUPPORTED
            )
            assert result.record.assessment.financial.assessment is None


def test_legacy_semantic_context_remains_descriptive_but_cannot_admit_new_response(
    connection,
):
    from test_revision_admission_execution import attempt
    from test_revision_context import seed

    from expense_approval.revision_admission import RevisionAction, RevisionOutcome
    from expense_approval.revision_context import RequestReason

    event, context = seed(connection, RequestReason.SEMANTIC_CLARIFICATION)
    with write_transaction(connection):
        assert (
            read_active_revision_context(
                connection,
                claim_id=context.state.anchor.claim_id,
                context_event_id=event,
            ).context
            == context
        )
        rejected = attempt(
            connection, event, context, action=RevisionAction.SEMANTIC_RESPONSE
        )
        assert rejected.outcome is RevisionOutcome.ACTION_NOT_ALLOWED
        assert rejected.reason_code.value == "CONTEXT_UNVERIFIABLE"
        assert rejected.before == rejected.after


@pytest.mark.parametrize("category", list(QUESTIONS))
def test_exact_six_category_questions_and_uncapped_path(
    connection, category, monkeypatch
):
    from test_semantic_prerequisite_reader import admit

    from expense_approval import _j1_application_financial as financial

    result = admit(
        connection,
        invoice_number=str(uuid4()),
        reimbursement_category=category.value,
        invoice_item_amount="200",
        requested_reimbursement="100",
    )
    captured_j1(connection, existing_claim_id=result.claim_id, label=category.value)
    source = captured(connection, claim_id=result.claim_id)
    if category.value in ("BUSINESS_HOTEL", "BUSINESS_TRANSPORT"):

        def no_consumption(*args, **kwargs):
            raise AssertionError("Uncapped application must not read consumption.")

        monkeypatch.setattr(financial, "read_consumed_allowance", no_consumption)
    with write_transaction(connection):
        record = apply(connection, source).record
        assert record.issued_question.text == QUESTIONS[category]
        assert record.issued_question.catalog_revision == CATALOG_REVISION


def test_tie_break_is_ascending_identifier_before_favorability(connection):
    source = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        for identifier in ("zzz", "aaa"):
            admit_semantic_execution(
                connection,
                evaluation_id=identifier,
                evaluation_run_id="tie",
                target=source.assessment.target_anchor,
                question_kind="J2",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=30),
            )
        selection = history._discover_candidates(
            connection, target=source.assessment.target_anchor
        )
        assert [item.evaluation_id for item in selection.candidates[:2]] == [
            "aaa",
            "zzz",
        ]
        assert (
            apply(
                connection, source, occurred_at=NOW + timedelta(seconds=40)
            ).record.outcome
            is app.ApplicationOutcome.SUPERSEDED
        )


@pytest.mark.parametrize("label", ["SUPPORTED", "UNRELATED", "INCONSISTENT", "UNCLEAR"])
def test_post_capture_deficit_retains_semantic_route(connection, label):
    source = captured(connection, label=label)
    consume(connection)
    with write_transaction(connection):
        result = apply(connection, source)
        assert result.record.outcome in (
            app.ApplicationOutcome.APPLIED,
            app.ApplicationOutcome.HANDOFF,
        )
        assert (
            result.record.assessment.financial.assessment.outcome.value
            == "EXCEEDS_ALLOWANCE"
        )


@pytest.mark.parametrize("body", ["{}", '{"answers":null}'])
def test_supported_interpretation_errors_are_technical(connection, body):
    source = captured(connection, body=body)
    with write_transaction(connection):
        result = apply(connection, source, settings=Settings(jev_min_confidence=0.8))
        assert result.record.reason == "TECHNICAL_FAILURE"
        assert result.record.failure is not None
        assert result.record.assessment.current_j1 is None


def test_changed_threshold_and_reconsideration(connection):
    source = captured(connection)
    with write_transaction(connection):
        blocked = apply(connection, source, settings=Settings(jev_min_confidence=0.8))
        assert blocked.record.reason == "THRESHOLDS_CHANGED"
        assert (
            blocked.record.assessment.financial.support
            is app.ObservationSupport.NOT_ASSESSED
        )
        assert blocked.record.assessment.current_j1 is None
        replay = apply(
            connection,
            source,
            operation_id=blocked.record.command.operation_id,
            settings=Settings(jev_min_confidence=0.8),
        )
        assert replay.record == blocked.record and replay.replayed
        accepted = apply(connection, source)
        assert accepted.record.outcome is app.ApplicationOutcome.APPLIED


@pytest.mark.parametrize("kind", ["pending", "failed", "matching"])
def test_new_j1_selection_never_substitutes_into_old_j2(connection, kind):
    source = captured(connection)
    with write_transaction(connection):
        later = admit_semantic_execution(
            connection,
            evaluation_id=str(uuid4()),
            evaluation_run_id="later",
            target=source.assessment.target_anchor,
            question_kind="J1",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=30),
        )
        if kind != "pending":
            capture_semantic_completion(
                connection,
                evaluation_id=later.admission.evaluation_id,
                claim_id=source.assessment.target_anchor.claim_id,
                completed_at=NOW + timedelta(seconds=31),
                response_json=response(later.assessment.request)
                if kind == "matching"
                else None,
                failure_code="TIMEOUT" if kind == "failed" else None,
            )
        result = apply(connection, source, occurred_at=NOW + timedelta(seconds=40))
        assert result.record.reason == "J1_SELECTION_CHANGED"
        assert (
            result.record.assessment.current_j1.selected_evaluation_id
            == later.admission.evaluation_id
        )
        assert (
            app.read_j2_application(
                connection, operation_id=result.record.command.operation_id
            )
            == result.record
        )


def test_technical_does_not_renew_j1_but_requires_original_history(connection):
    source = captured(connection, failure="TIMEOUT")
    captured_j1(
        connection,
        existing_claim_id=source.assessment.target_anchor.claim_id,
        label="OTHER",
        admitted_at=NOW + timedelta(seconds=30),
    )
    with write_transaction(connection):
        result = apply(connection, source, occurred_at=NOW + timedelta(seconds=40))
        assert result.record.reason == "TECHNICAL_FAILURE"
        assert result.record.assessment.current_j1 is None


@pytest.mark.parametrize("legacy", [False, True])
def test_new_pending_candidates_block_fallback(connection, legacy):
    source = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        if legacy:
            create_evaluation(
                connection,
                evaluation_id="later-legacy",
                claim_id=source.assessment.target_anchor.claim_id,
                evidence_version=1,
                evaluation_run_id="legacy",
                question_kind="J2",
                question_revision=source.assessment.request.question_revision,
                model_version=source.assessment.request.model_version,
                expected_status=None,
                expected_state_version=1,
                started_at=NOW + timedelta(seconds=30),
                input_snapshot_json=source.assessment.request.input_snapshot_json,
            )
        else:
            admit_semantic_execution(
                connection,
                evaluation_id="later",
                evaluation_run_id="pending",
                target=source.assessment.target_anchor,
                question_kind="J2",
                settings=Settings(),
                admitted_at=NOW + timedelta(seconds=30),
            )
        result = apply(connection, source, occurred_at=NOW + timedelta(seconds=40))
        assert result.record.outcome is app.ApplicationOutcome.SUPERSEDED
        assert result.record.assessment is None


@pytest.mark.parametrize("seconds", [19, 24])
def test_historical_handoff_survives_later_backdated_admission(connection, seconds):
    source = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        result = apply(connection, source)
    with write_transaction(connection):
        later = admit_semantic_execution(
            connection,
            evaluation_id="backdated",
            evaluation_run_id="later-insertion",
            target=source.assessment.target_anchor,
            question_kind="J2",
            settings=Settings(),
            admitted_at=NOW + timedelta(seconds=seconds),
        )
        assert later.admission is not None
        assert (
            app.read_j2_application(
                connection, operation_id=result.record.command.operation_id
            )
            == result.record
        )
        # No insertion order is inferred from supplied start time.
        current = history._discover_candidates(
            connection, target=source.assessment.target_anchor
        )
        assert current.selected_evaluation_id == (
            source.evaluation_id if seconds == 19 else "backdated"
        )
        duplicate = apply(connection, source)
        assert duplicate.record.outcome is app.ApplicationOutcome.ALREADY_RECORDED


def test_normal_handoff_does_not_close_anchor(connection):
    first = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        handoff = apply(connection, first)
    later = captured(
        connection,
        claim_id=first.assessment.target_anchor.claim_id,
        label="UNRELATED",
        seconds=30,
    )
    with write_transaction(connection):
        restricted = apply(connection, later)
        assert restricted.record.reason == "J2_UNRELATED"
        assert (
            app.read_j2_application(
                connection, operation_id=handoff.record.command.operation_id
            )
            == handoff.record
        )


@pytest.mark.parametrize(
    "mutation",
    [
        "missing-issuer",
        "opaque-issuer",
        "wrong-text",
        "wrong-question-owner",
        "unknown-catalog",
        "duplicate-issuer",
    ],
)
def test_mandatory_question_origin_cannot_fall_back(connection, mutation):
    source = captured(connection)
    with write_transaction(connection):
        result = apply(connection, source)
        record = result.record
    with write_transaction(connection):
        with corruption(connection):
            if mutation == "missing-issuer":
                connection.execute(
                    "DELETE FROM claim_events WHERE event_id=?",
                    (record.command.operation_id,),
                )
            elif mutation == "opaque-issuer":
                connection.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    ('{"format":"future","version":2}', record.command.operation_id),
                )
            elif mutation == "wrong-question-owner":
                connection.execute(
                    "UPDATE claim_events SET evaluation_id=NULL WHERE event_id=?",
                    (record.issued_question.event_id,),
                )
            elif mutation == "duplicate-issuer":
                value = replace(record.command, operation_id=str(uuid4()))
                duplicate = replace(record, command=value)
                connection.execute(
                    "INSERT INTO claim_events SELECT ?,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,? FROM claim_events WHERE event_id=?",
                    (
                        value.operation_id,
                        app.encode_j2_application(duplicate),
                        record.command.operation_id,
                    ),
                )
            else:
                row = connection.execute(
                    "SELECT details_json FROM claim_events WHERE event_id=?",
                    (record.issued_question.event_id,),
                ).fetchone()
                value = json.loads(row[0])
                value["text" if mutation == "wrong-text" else "question_revision"] = (
                    "changed"
                )
                connection.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (json.dumps(value), record.issued_question.event_id),
                )
        if mutation in ("missing-issuer", "opaque-issuer"):
            lookup = read_active_revision_context(
                connection,
                claim_id=record.command.target.claim_id,
                context_event_id=record.issued_context_event_id,
            )
            assert (
                lookup.context is None
                and lookup.reason_code.value == "CONTEXT_UNVERIFIABLE"
            )
        else:
            with pytest.raises(
                (MalformedAdmissionContext, app.MalformedJ2ApplicationHistory)
            ):
                read_active_revision_context(
                    connection,
                    claim_id=record.command.target.claim_id,
                    context_event_id=record.issued_context_event_id,
                )
        assert not _FRAMES.get() and not _EXECUTIONS.get()


def test_strict_decoder_and_question_catalog(connection):
    assert len(QUESTIONS) == 6 and CATALOG_REVISION == "j2-purpose-clarification-v1"
    source = captured(connection)
    with write_transaction(connection):
        record = apply(connection, source).record
        value = json.loads(app.encode_j2_application(record))
        value["record"]["fields"]["canonical_operation_id"] = str(uuid4())
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.decode_j2_application(json.dumps(value))
        text = app.encode_j2_application(record)
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.decode_j2_application(text[:-1] + ',"version":1}')
        value = json.loads(text)
        value["version"] = 2
        with pytest.raises(app.UnsupportedJ2ApplicationHistory):
            app.decode_j2_application(json.dumps(value))


@pytest.mark.parametrize("source_kind", ["J1", "J2"])
def test_unsupported_required_execution_is_not_technical_referral(
    connection, source_kind
):
    source = captured(connection, failure="TIMEOUT")
    identifier = (
        source.selected_j1_evaluation_id
        if source_kind == "J1"
        else source.evaluation_id
    )
    with write_transaction(connection):
        document = json.loads(
            connection.execute(
                "SELECT capture_json FROM semantic_execution_captures WHERE evaluation_id=?",
                (identifier,),
            ).fetchone()[0]
        )
        document["version"] = 2
        with corruption(connection):
            connection.execute(
                "UPDATE semantic_execution_captures SET capture_json=? WHERE evaluation_id=?",
                (json.dumps(document), identifier),
            )
        result = apply(connection, source)
        assert result.record.reason == "SOURCE_UNSUPPORTED"
        assert result.record.failure is result.record.recommendation is None
        assert (
            result.record.assessment.financial.support
            is app.ObservationSupport.NOT_ASSESSED
        )


@pytest.mark.parametrize("damage", ["missing", "wrong-family"])
def test_exact_canonical_link_checked_before_opaque_sibling(connection, damage):
    source = captured(connection, label="SUPPORTED")
    with write_transaction(connection):
        accepted = apply(connection, source).record
        duplicate = apply(connection, source).record
        with corruption(connection):
            if damage == "missing":
                connection.execute(
                    "DELETE FROM claim_events WHERE event_id=?",
                    (accepted.command.operation_id,),
                )
            else:
                connection.execute(
                    "UPDATE claim_events SET event_kind='OTHER' WHERE event_id=?",
                    (accepted.command.operation_id,),
                )
            connection.execute(
                "INSERT INTO claim_events SELECT ?,claim_id,occurred_at,event_kind,evidence_version,revision_id,evaluation_id,from_status,to_status,? FROM claim_events WHERE event_id=?",
                (
                    str(uuid4()),
                    '{"format":"future","version":2}',
                    duplicate.command.operation_id,
                ),
            )
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.read_j2_application(
                connection, operation_id=duplicate.command.operation_id
            )


def test_catalog_unsupported_cannot_hide_known_artifact_contradiction(connection):
    source = captured(connection)
    with write_transaction(connection):
        record = apply(connection, source).record
        value = json.loads(app.encode_j2_application(record))
        value["record"]["fields"]["issued_question"]["fields"]["catalog_revision"] = (
            "future-catalog"
        )
        with corruption(connection):
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(value), record.command.operation_id),
            )
            connection.execute(
                "UPDATE claim_events SET evaluation_id=NULL WHERE event_id=?",
                (record.issued_question.event_id,),
            )
        with pytest.raises(app.MalformedJ2ApplicationHistory):
            app.read_j2_application(
                connection, operation_id=record.command.operation_id
            )
