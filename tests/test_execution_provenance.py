"""Direct immutable fixtures only; no admission/capture producers are exposed."""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, anchor
from test_semantic_prerequisite_retry import failed, response

from expense_approval._semantic_execution_codec import encode_interpretation
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import create_evaluation
from expense_approval.semantic_execution import (
    ExecutionAdmission,
    ExecutionCapture,
    ExecutionEvidence,
    MalformedExecutionProvenance,
    UnsupportedExecutionProvenance,
    decode_execution_admission,
    decode_execution_capture,
    encode_execution_admission,
    encode_execution_capture,
    read_execution_provenance,
)
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus as Status,
)
from expense_approval.semantic_prerequisites import assess_semantic_prerequisites
from expense_approval.semantic_responses import (
    InterpretedChoice,
    ResponseInterpretationError,
)
from expense_approval.settings import Settings


@pytest.fixture(autouse=True)
def trusted_legacy_origin_premise(monkeypatch):
    """Build pre-M16 semantic admission fixtures; actual J2-origin tests are separate."""
    from expense_approval import _j2_application_origin

    monkeypatch.setattr(
        _j2_application_origin,
        "require_semantic_lineage",
        lambda connection, context: None,
    )


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "execution.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def connection(path):
    with connect_database(path) as c:
        yield c


def admission_fixture(c, claim_id, kind="J1", *, at=None, retry=None, settings=None):
    """Test SQL records model the approved writer, never a production wrapper."""
    at = at or NOW + timedelta(seconds=10)
    assessment = assess_semantic_prerequisites(
        c,
        target=anchor(c, claim_id),
        question_kind=kind,
        settings=settings or Settings(),
        retry_evaluation_id=retry,
    )
    request = assessment.request
    identifier, run = str(uuid4()), str(uuid4())
    row = c.execute(
        "SELECT normalized_employee_id,normalized_merchant_name,normalized_invoice_number,invoice_line_number FROM claims WHERE claim_id=?",
        (claim_id,),
    ).fetchone()
    from datetime import date

    invoice = c.execute(
        "SELECT invoice_date FROM claim_revisions WHERE revision_id=?",
        (request.anchor.revision_id,),
    ).fetchone()[0]
    e = ExecutionEvidence(
        tuple(row),
        date.fromisoformat(invoice),
        request.selected_category,
        Decimal("1200"),
        Decimal("1000"),
        NOW,
        NOW.date(),
    )
    record = ExecutionAdmission(
        identifier,
        run,
        at,
        assessment,
        e,
        assessment.historical_j1.selected_evaluation_id
        if assessment.historical_j1
        else None,
    )
    create_evaluation(
        c,
        evaluation_id=identifier,
        claim_id=claim_id,
        evidence_version=request.anchor.evidence_version,
        evaluation_run_id=run,
        question_kind=kind,
        question_revision=request.question_revision,
        model_version=request.model_version,
        expected_status=request.anchor.status,
        expected_state_version=request.anchor.state_version,
        started_at=at,
        input_snapshot_json=request.input_snapshot_json,
    )
    c.execute(
        "INSERT INTO semantic_execution_admissions VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            claim_id,
            request.anchor.revision_id,
            request.anchor.evidence_version,
            request.anchor.status,
            request.anchor.state_version,
            at.isoformat(),
            record.selected_j1_evaluation_id,
            retry,
            encode_execution_admission(record),
        ),
    )
    return record


def capture_fixture(
    c,
    admission,
    *,
    body=None,
    failure=None,
    revision="j1-j2-choice-v1",
    at=None,
    observed=None,
):
    a = admission.assessment
    body = response(a.request) if body is None and failure is None else body
    instant = at or admission.admitted_at + timedelta(seconds=1)
    observed = observed or a.target_anchor
    interpretation = None
    if failure is None:
        try:
            result = InterpretedChoice(
                request=a.request,
                response_json=body,
                min_confidence=a.min_confidence,
                min_probability_margin=a.min_probability_margin,
            )
        except ResponseInterpretationError as error:
            result = error
        interpretation = encode_interpretation(result)
    value = ExecutionCapture(
        admission.evaluation_id,
        a.target_anchor.claim_id,
        instant,
        body,
        failure,
        None if observed == a.target_anchor else "STALE",
        observed,
        revision if failure is None else None,
        interpretation,
    )
    c.execute(
        "UPDATE evaluations SET completed_at=?,response_json=?,error_json=?,write_disposition=? WHERE evaluation_id=?",
        (
            instant.isoformat(),
            body,
            json.dumps({"code": failure}) if failure else None,
            value.disposition,
            admission.evaluation_id,
        ),
    )
    c.execute(
        "INSERT INTO semantic_execution_captures VALUES (?,?,?,?)",
        (
            admission.evaluation_id,
            value.claim_id,
            instant.isoformat(),
            encode_execution_capture(value),
        ),
    )
    return value


@contextmanager
def corruption(c):
    """Restore protective DDL before invoking a schema-validating reader."""
    triggers = c.execute(
        "SELECT name,sql FROM sqlite_schema WHERE type='trigger'"
    ).fetchall()
    for name, _ in triggers:
        c.execute(f'DROP TRIGGER "{name}"')
    try:
        yield
    finally:
        for _, sql in triggers:
            c.execute(sql)


def mutate_document(c, table, key, mutate):
    column = "admission_json" if table.endswith("admissions") else "capture_json"
    text = c.execute(
        f"SELECT {column} FROM {table} WHERE evaluation_id=?", (key,)
    ).fetchone()[0]
    value = json.loads(text)
    mutate(value)
    with corruption(c):
        c.execute(
            f"UPDATE {table} SET {column}=? WHERE evaluation_id=?",
            (json.dumps(value), key),
        )


def read(c, record):
    return read_execution_provenance(c, evaluation_id=record.evaluation_id)


@pytest.mark.parametrize(
    "channel", ["pending", "success", "failure", "invalid", "unsupported_revision"]
)
def test_roundtrip_and_lifecycle_with_real_admission(connection, channel):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        assert decode_execution_admission(encode_execution_admission(record)) == record
        if channel != "pending":
            capture = capture_fixture(
                connection,
                record,
                failure="TIMEOUT" if channel == "failure" else None,
                body="{}" if channel == "invalid" else None,
                revision="future"
                if channel == "unsupported_revision"
                else "j1-j2-choice-v1",
            )
            assert (
                decode_execution_capture(encode_execution_capture(capture)) == capture
            )
        before = connection.total_changes
        result = read(connection, record)
        assert result.status is (
            Status.ADMITTED_ONLY
            if channel == "pending"
            else Status.UNSUPPORTED
            if channel == "unsupported_revision"
            else Status.CAPTURED
        )
        assert connection.total_changes == before and connection.in_transaction
        with pytest.raises(FrozenInstanceError):
            record.evaluation_id = "change"


def test_j2_requires_selected_captured_j1_and_retains_reassessment(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, source)
        target = admission_fixture(
            connection,
            admitted.claim_id,
            "J2",
            at=NOW + timedelta(seconds=20),
            settings=Settings(jev_min_confidence=0.6),
        )
        assert read(connection, target).status is Status.ADMITTED_ONLY
        assert (
            target.assessment.historical_j1.min_confidence
            != source.assessment.min_confidence
        )
        capture_fixture(connection, target)
        assert read(connection, target).status is Status.CAPTURED


@pytest.mark.parametrize("witness", ["retry", "j1"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("unsupported", [False, True])
def test_historical_witness_chronology_precedes_unsupported(
    connection, witness, delta, unsupported
):
    admitted = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, admitted.claim_id)
        capture = capture_fixture(
            connection, source, failure="TIMEOUT" if witness == "retry" else None
        )
        # Construct consistent fixture first; then model persisted clock corruption.
        target = admission_fixture(
            connection,
            admitted.claim_id,
            "J1" if witness == "retry" else "J2",
            at=capture.completed_at + timedelta(seconds=max(delta, 0)),
            retry=source.evaluation_id if witness == "retry" else None,
        )
        instant = capture.completed_at + timedelta(seconds=delta)
        target = replace(target, admitted_at=instant)
        with corruption(connection):
            connection.execute(
                "UPDATE evaluations SET started_at=? WHERE evaluation_id=?",
                (instant.isoformat(), target.evaluation_id),
            )
            connection.execute(
                "UPDATE semantic_execution_admissions SET admitted_at=?,admission_json=? WHERE evaluation_id=?",
                (
                    instant.isoformat(),
                    encode_execution_admission(target),
                    target.evaluation_id,
                ),
            )
        if unsupported:
            mutate_document(
                connection,
                "semantic_execution_admissions",
                target.evaluation_id,
                lambda d: d.update(version=8),
            )
        if delta < 0:
            with pytest.raises(MalformedExecutionProvenance):
                read(connection, target)
        else:
            assert read(connection, target).status is (
                Status.UNSUPPORTED if unsupported else Status.ADMITTED_ONLY
            )


@pytest.mark.parametrize(
    "field,value",
    [
        ("evaluation_run_id", "different"),
        ("question_revision", "different"),
        ("input_snapshot_json", "{}"),
        ("expected_state_version", 2),
        ("started_at", "2026-10-31T12:00:11+00:00"),
    ],
)
def test_row_document_contradictions(connection, field, value):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        with corruption(connection):
            connection.execute(
                f"UPDATE evaluations SET {field}=? WHERE evaluation_id=?",
                (value, record.evaluation_id),
            )
        with pytest.raises(MalformedExecutionProvenance):
            read(connection, record)


@pytest.mark.parametrize("version", [1, 7])
def test_recognized_coordinate_contradiction_beats_opaque_document(connection, version):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        mutate_document(
            connection,
            "semantic_execution_admissions",
            record.evaluation_id,
            lambda d: d.update(version=version),
        )
        with corruption(connection):
            connection.execute(
                "UPDATE semantic_execution_admissions SET expected_state_version=2 WHERE evaluation_id=?",
                (record.evaluation_id,),
            )
        with pytest.raises(MalformedExecutionProvenance):
            read(connection, record)


@pytest.mark.parametrize(
    "damage", ["findings", "response", "disposition", "chronology"]
)
@pytest.mark.parametrize("unsupported", [False, True])
def test_capture_corruption_and_precedence(connection, damage, unsupported):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture_fixture(
            connection, record, revision="future" if unsupported else "j1-j2-choice-v1"
        )
        if damage == "findings":
            mutate_document(
                connection,
                "semantic_execution_captures",
                record.evaluation_id,
                lambda d: d["value"]["fields"].update(interpretation_json="{}"),
            )
        else:
            column, value = {
                "response": ("response_json", "{}"),
                "disposition": ("write_disposition", "STALE"),
                "chronology": (
                    "completed_at",
                    (record.admitted_at - timedelta(seconds=1)).isoformat(),
                ),
            }[damage]
            with corruption(connection):
                connection.execute(
                    f"UPDATE evaluations SET {column}=? WHERE evaluation_id=?",
                    (value, record.evaluation_id),
                )
        if damage == "findings" and unsupported:
            assert read(connection, record).status is Status.UNSUPPORTED
        else:
            with pytest.raises(MalformedExecutionProvenance):
                read(connection, record)


def test_unattested_is_defensive_not_repaired(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        connection.execute(
            "UPDATE evaluations SET completed_at=?,error_json=? WHERE evaluation_id=?",
            (
                (record.admitted_at + timedelta(seconds=1)).isoformat(),
                '{"code":"TIMEOUT"}',
                record.evaluation_id,
            ),
        )
        assert read(connection, record).status is Status.COMPLETED_UNATTESTED


def test_read_historical_capture_ignores_later_state_and_allowance(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, record)
        before = read(connection, record)
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=2 WHERE claim_id=?",
            (admitted.claim_id,),
        )
        assert read(connection, record) == before


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE semantic_execution_admissions SET admitted_at='changed'",
        "DELETE FROM semantic_execution_admissions",
        "INSERT OR REPLACE INTO semantic_execution_admissions SELECT * FROM semantic_execution_admissions",
        "UPDATE evaluations SET evaluation_run_id='changed'",
        "DELETE FROM evaluations",
        "INSERT OR REPLACE INTO evaluations SELECT * FROM evaluations",
    ],
)
def test_immutability_before_completion(connection, sql):
    admitted = admit(connection)
    with write_transaction(connection):
        admission_fixture(connection, admitted.claim_id)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE semantic_execution_captures SET completed_at='changed'",
        "DELETE FROM semantic_execution_captures",
        "INSERT OR REPLACE INTO semantic_execution_captures SELECT * FROM semantic_execution_captures",
    ],
)
def test_capture_immutability(connection, sql):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, record)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(sql)


def test_reader_requires_transaction_and_preserves_connection(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
    with pytest.raises(ValueError):
        read(connection, record)
    connection.execute("BEGIN")
    connection.row_factory = lambda cursor, row: tuple(row)
    factory = connection.row_factory
    try:
        assert read(connection, record).status is Status.ADMITTED_ONLY
        assert connection.row_factory is factory and connection.in_transaction
    finally:
        connection.rollback()


def test_legacy_absence_and_missing_lookup(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        from expense_approval.semantic_requests import build_semantic_request

        material = build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind="J1"
        )
        identifier = failed(connection, material)
        assert (
            read_execution_provenance(connection, evaluation_id=identifier).status
            is Status.ABSENT
        )
        with pytest.raises(LookupError):
            read_execution_provenance(connection, evaluation_id="missing")


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        '{"format":"jev-execution-admission","version":true}',
        '{"format":"jev-execution-admission","version":1,"version":2}',
        '{"format":"jev-execution-admission","version":1,"value":NaN}',
    ],
)
def test_bad_and_unsupported_codecs(text):
    with pytest.raises((MalformedExecutionProvenance, UnsupportedExecutionProvenance)):
        decode_execution_admission(text)


def test_timezone_equivalence_in_history(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        instant = (NOW + timedelta(seconds=10)).astimezone(
            timezone(timedelta(hours=5, minutes=30))
        )
        record = admission_fixture(connection, admitted.claim_id, at=instant)
        capture_fixture(connection, record)
        assert read(connection, record).status is Status.CAPTURED


@pytest.mark.parametrize(
    "reason",
    [
        "J1_UNRELIABLE",
        "SEMANTIC_CLARIFICATION",
        "J1_MIXED_ITEMS",
        "J1_CATEGORY_MISMATCH",
    ],
)
def test_accepted_response_context_and_receipt_history(connection, reason):
    from test_revision_admission_execution import attempt
    from test_revision_context import ACTIONS
    from test_revision_response_admission import seed_counts

    from expense_approval.revision_admission import RevisionCounters
    from expense_approval.revision_context import RequestReason

    reason = RequestReason(reason)
    event, context = seed_counts(connection, reason, RevisionCounters(0, 0, 0, 0))
    with write_transaction(connection):
        accepted = attempt(connection, event, context, action=ACTIONS[reason])
        record = admission_fixture(
            connection, accepted.claim_id, at=NOW + timedelta(days=1)
        )
        capture_fixture(connection, record)
        assert read(connection, record).status is Status.CAPTURED
        # A later context does not replace the admission's saved context.
        before = read(connection, record)
        connection.execute(
            "UPDATE claims SET status='CANCELLED',state_version=state_version+1 WHERE claim_id=?",
            (accepted.claim_id,),
        )
        assert read(connection, record) == before


def test_capture_staleness_uses_recorded_observation(connection):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        observed = replace(
            record.assessment.target_anchor, status="CANCELLED", state_version=2
        )
        capture = capture_fixture(connection, record, observed=observed)
        assert read(connection, record).capture == capture
        connection.execute(
            "UPDATE claims SET status='HUMAN_REVIEW',state_version=3 WHERE claim_id=?",
            (admitted.claim_id,),
        )
        assert read(connection, record).capture == capture


@pytest.mark.parametrize("location", ["admission", "capture", "witness"])
@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("internal"),
        MemoryError("resource"),
        RecursionError("resource"),
        OverflowError("resource"),
    ],
)
def test_unexpected_errors_preserve_identity_and_pending_work(
    connection, monkeypatch, location, error
):
    import expense_approval._semantic_execution_provenance as reader

    admitted = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, source)
        record = (
            admission_fixture(
                connection, admitted.claim_id, "J2", at=NOW + timedelta(seconds=20)
            )
            if location == "witness"
            else source
        )

        def fail(*args, **kwargs):
            raise error

        name = {
            "admission": "_admission_details",
            "capture": "_validate_interpretation",
            "witness": "_stamp",
        }[location]
        monkeypatch.setattr(reader, name, fail)
        before = connection.total_changes
        with pytest.raises(type(error)) as caught:
            read(connection, record)
        assert caught.value is error
        assert connection.in_transaction and connection.total_changes == before


@pytest.mark.parametrize(
    "field",
    [
        "interpretation_revision",
        "interpretation_json",
        "response_json",
        "observed_anchor",
        "claim_id",
    ],
)
def test_capture_document_fields_are_corroborated(connection, field):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, record)
        values = {
            "interpretation_revision": None,
            "interpretation_json": "{}",
            "response_json": "{}",
            "observed_anchor": {
                "record": "EvidenceAnchor",
                "fields": {
                    "claim_id": admitted.claim_id,
                    "revision_id": record.assessment.target_anchor.revision_id,
                    "evidence_version": 1,
                    "status": "CANCELLED",
                    "state_version": 2,
                },
            },
            "claim_id": "different",
        }
        mutate_document(
            connection,
            "semantic_execution_captures",
            record.evaluation_id,
            lambda d: d["value"]["fields"].update({field: values[field]}),
        )
        with pytest.raises(MalformedExecutionProvenance):
            read(connection, record)


def test_reader_does_not_reconstruct_authority_from_current_eligibility(
    connection, monkeypatch
):
    import expense_approval.historical_j1 as history
    import expense_approval.semantic_prerequisites as prerequisites

    admitted = admit(connection)
    with write_transaction(connection):
        source = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, source)
        target = admission_fixture(
            connection, admitted.claim_id, "J2", at=NOW + timedelta(seconds=20)
        )

        def forbidden(*args, **kwargs):
            pytest.fail(
                "Historical corroboration must not call current assessors/selectors"
            )

        monkeypatch.setattr(prerequisites, "assess_semantic_prerequisites", forbidden)
        monkeypatch.setattr(history, "resolve_historical_j1", forbidden)
        assert read(connection, target).status is Status.ADMITTED_ONLY


@pytest.mark.parametrize(
    "field",
    [
        "evaluation_id",
        "evaluation_run_id",
        "admitted_at",
        "assessment",
        "evidence",
        "selected_j1_evaluation_id",
    ],
)
def test_admission_fields_reject_invalid_types(connection, field):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        with pytest.raises((TypeError, ValueError)):
            replace(record, **{field: object()})


@pytest.mark.parametrize(
    "damage", ["extra", "wrong_type_tag", "fraction", "derived_request"]
)
def test_supported_codec_grammar_is_closed_and_checks_derived_values(
    connection, damage
):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        value = json.loads(encode_execution_admission(record))
        fields = value["value"]["fields"]
        if damage == "extra":
            value["unexpected"] = True
        elif damage == "wrong_type_tag":
            fields["evidence"]["record"] = "os.system"
        elif damage == "fraction":
            fields["assessment"]["fields"]["min_confidence"]["denominator"] = "0"
        else:
            fields["assessment"]["fields"]["request"]["fields"][
                "_input_snapshot_json"
            ] = "{}"
        with pytest.raises(MalformedExecutionProvenance):
            decode_execution_admission(json.dumps(value))


@pytest.mark.parametrize(
    "defect",
    [
        "capture_without_admission",
        "unfinished_capture",
        "missing_receipt",
        "unsupported_receipt_and_bad_capture",
    ],
)
def test_missing_and_contradictory_required_records(connection, defect):
    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture_fixture(connection, record)
        connection.execute("SAVEPOINT corrupt_history")
        if defect == "unsupported_receipt_and_bad_capture":
            with corruption(connection):
                row = connection.execute(
                    "SELECT details_json FROM claim_events WHERE event_id=?",
                    (record.assessment.admission.event_id,),
                ).fetchone()
                receipt = json.loads(row[0])
                receipt["version"] = 8
                connection.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (json.dumps(receipt), record.assessment.admission.event_id),
                )
                connection.execute(
                    "UPDATE evaluations SET response_json='{}' WHERE evaluation_id=?",
                    (record.evaluation_id,),
                )
        else:
            connection.execute("PRAGMA defer_foreign_keys=ON")
            with corruption(connection):
                if defect == "capture_without_admission":
                    connection.execute(
                        "DELETE FROM semantic_execution_admissions WHERE evaluation_id=?",
                        (record.evaluation_id,),
                    )
                elif defect == "unfinished_capture":
                    connection.execute(
                        "UPDATE evaluations SET completed_at=NULL,response_json=NULL,write_disposition=NULL WHERE evaluation_id=?",
                        (record.evaluation_id,),
                    )
                else:
                    connection.execute(
                        "DELETE FROM claim_events WHERE event_id=?",
                        (record.assessment.admission.event_id,),
                    )
        with pytest.raises(MalformedExecutionProvenance):
            read(connection, record)
        # Restore deliberately damaged fixtures before committing the test.
        connection.execute("ROLLBACK TO corrupt_history")
        connection.execute("RELEASE corrupt_history")


@pytest.mark.parametrize("missing_question", [False, True])
def test_opaque_context_cannot_hide_required_question_associations(
    connection, missing_question
):
    from test_revision_admission_execution import attempt
    from test_revision_response_admission import seed_counts

    from expense_approval.revision_admission import RevisionAction, RevisionCounters
    from expense_approval.revision_context import RequestReason

    event, context = seed_counts(
        connection, RequestReason.SEMANTIC_CLARIFICATION, RevisionCounters(0, 0, 0, 0)
    )
    with write_transaction(connection):
        accepted = attempt(
            connection, event, context, action=RevisionAction.SEMANTIC_RESPONSE
        )
        record = admission_fixture(
            connection, accepted.claim_id, at=NOW + timedelta(days=1)
        )
        with corruption(connection):
            row = connection.execute(
                "SELECT details_json FROM claim_events WHERE event_id=?",
                (record.assessment.context.event_id,),
            ).fetchone()
            document = json.loads(row[0])
            document["context_after"]["version"] = 8
            connection.execute(
                "UPDATE claim_events SET details_json=? WHERE event_id=?",
                (json.dumps(document), record.assessment.context.event_id),
            )
            if missing_question:
                connection.execute(
                    "DELETE FROM claim_events WHERE event_id=?",
                    (context.obligation.question_event_id,),
                )
        if missing_question:
            with pytest.raises(MalformedExecutionProvenance):
                read(connection, record)
        else:
            assert read(connection, record).status is Status.UNSUPPORTED


def test_v1_wire_contract_ignores_future_dataclass_fields_and_class_names(
    connection, monkeypatch
):
    from dataclasses import make_dataclass

    from expense_approval.semantic_prerequisites import PrerequisiteMode

    admitted = admit(connection)
    with write_transaction(connection):
        record = admission_fixture(connection, admitted.claim_id)
        capture = capture_fixture(connection, record)
        original = encode_execution_admission(record)
        original_capture = encode_execution_capture(capture)
        future_field = make_dataclass(
            "Future", [("future_optional", int, 42)]
        ).__dataclass_fields__["future_optional"]
        for kind in (
            ExecutionAdmission,
            ExecutionCapture,
            type(record.assessment),
            type(record.assessment.request),
        ):
            monkeypatch.setattr(
                kind,
                "__dataclass_fields__",
                {**kind.__dataclass_fields__, "future_optional": future_field},
            )
            monkeypatch.setattr(kind, "future_optional", 42, raising=False)
        names = [
            (kind, kind.__name__) for kind in (ExecutionAdmission, PrerequisiteMode)
        ]
        try:
            for kind, name in names:
                type.__setattr__(kind, "__name__", "RenamedFuture" + name)
            assert encode_execution_admission(record) == original
            assert encode_execution_capture(capture) == original_capture
            assert decode_execution_admission(original) == record
            assert decode_execution_capture(original_capture) == capture
        finally:
            for kind, name in names:
                type.__setattr__(kind, "__name__", name)
        # Adding a member to the historical document is still rejected.
        value = json.loads(original)
        value["value"]["fields"]["future_optional"] = 42
        with pytest.raises(MalformedExecutionProvenance):
            decode_execution_admission(json.dumps(value))


@pytest.mark.parametrize("opaque", [False, True])
@pytest.mark.parametrize("link", ["named", "absent", "different"])
def test_persisted_eligible_retry_requires_affirmative_named_link(
    connection, opaque, link
):
    from test_semantic_prerequisite_retry import failure_context

    from expense_approval.semantic_requests import build_semantic_request

    admitted = admit(connection)
    with write_transaction(connection):
        material = build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind="J1"
        )
        witness = failed(connection, material)
        other = failed(connection, material)
        with corruption(connection):
            failure_context(connection, material, witness)
        record = admission_fixture(connection, admitted.claim_id, retry=witness)
        assert read(connection, record).status is Status.ADMITTED_ONLY
        with corruption(connection):
            if link != "named":
                connection.execute(
                    "UPDATE claim_events SET evaluation_id=? WHERE event_id=?",
                    (
                        None if link == "absent" else other,
                        record.assessment.context.event_id,
                    ),
                )
            if opaque:
                row = connection.execute(
                    "SELECT details_json FROM claim_events WHERE event_id=?",
                    (record.assessment.context.event_id,),
                ).fetchone()
                document = json.loads(row[0])
                document["context_after"]["version"] = 8
                connection.execute(
                    "UPDATE claim_events SET details_json=? WHERE event_id=?",
                    (json.dumps(document), record.assessment.context.event_id),
                )
        before = connection.total_changes
        if link != "named":
            with pytest.raises(MalformedExecutionProvenance):
                read(connection, record)
        else:
            assert read(connection, record).status is (
                Status.UNSUPPORTED if opaque else Status.ADMITTED_ONLY
            )
        assert connection.in_transaction and connection.total_changes == before


def test_retry_with_opaque_required_request_remains_unsupported(connection):
    from test_semantic_prerequisite_retry import failure_context

    from expense_approval.semantic_requests import build_semantic_request

    admitted = admit(connection)
    with write_transaction(connection):
        material = build_semantic_request(
            connection, claim_id=admitted.claim_id, question_kind="J1"
        )
        witness = failed(connection, material)
        with corruption(connection):
            failure_context(connection, material, witness)
        record = admission_fixture(connection, admitted.claim_id, retry=witness)
        with corruption(connection):
            envelope = json.loads(material.input_snapshot_json)
            envelope["version"] = 8
            connection.execute(
                "UPDATE evaluations SET input_snapshot_json=? WHERE evaluation_id=?",
                (json.dumps(envelope), witness),
            )
        assert read(connection, record).status is Status.UNSUPPORTED


@pytest.mark.parametrize("state_offset", [-1, 0, 1])
def test_context_scope_excludes_identifiable_malformed_later_event(
    connection, state_offset
):
    from test_revision_admission_execution import attempt
    from test_revision_response_admission import seed_counts

    from expense_approval.revision_admission import RevisionAction, RevisionCounters
    from expense_approval.revision_context import CONTEXT_ESTABLISHED, RequestReason

    event, context = seed_counts(
        connection, RequestReason.SEMANTIC_CLARIFICATION, RevisionCounters(0, 0, 0, 0)
    )
    with write_transaction(connection):
        accepted = attempt(
            connection, event, context, action=RevisionAction.SEMANTIC_RESPONSE
        )
        record = admission_fixture(
            connection, accepted.claim_id, at=NOW + timedelta(days=1)
        )
        capture_fixture(connection, record)
        original = read(connection, record)
        target = record.assessment.target_anchor
        row = connection.execute(
            "SELECT details_json FROM claim_events WHERE event_id=?",
            (record.assessment.context.event_id,),
        ).fetchone()
        envelope = json.loads(row[0])["context_after"]
        envelope["anchor"]["state_version"] = target.state_version + state_offset
        # Identifiable boundary coordinate, independently malformed context body.
        envelope["mode"] = "INVALID_CONTEXT_MODE"
        connection.execute(
            "INSERT INTO claim_events (event_id,claim_id,occurred_at,event_kind,evidence_version,revision_id,from_status,to_status,details_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "later-malformed",
                accepted.claim_id,
                (NOW + timedelta(days=2)).isoformat(),
                CONTEXT_ESTABLISHED,
                target.evidence_version,
                target.revision_id,
                target.status,
                target.status,
                json.dumps({"context_after": envelope}),
            ),
        )
        if state_offset > 0:
            assert read(connection, record) == original
        else:
            with pytest.raises(MalformedExecutionProvenance):
                read(connection, record)
