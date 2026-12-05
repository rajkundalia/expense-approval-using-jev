"""Fresh execution admission and durable historical replay; no dispatch."""

from datetime import date, datetime
from decimal import Decimal

from expense_approval._revision_admission_replay import _IDENTITY
from expense_approval.database import UnsupportedDatabaseSchema, validate_schema
from expense_approval.evaluation_store import (
    _normalize_timestamp,
    _require_write_transaction,
    create_evaluation,
    get_evaluation,
)
from expense_approval.initial_admission import _one
from expense_approval.semantic_execution import (
    ExecutionAdmission,
    ExecutionAdmissionConflict,
    ExecutionAdmissionResult,
    ExecutionEvidence,
    UnsupportedExecutionProvenance,
    encode_execution_admission,
    read_execution_provenance,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionBlocker as Blocker,
)
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome as Outcome,
)
from expense_approval.semantic_execution import (
    ExecutionProvenanceStatus as Status,
)
from expense_approval.semantic_prerequisites import (
    PrerequisiteOutcome,
    assess_semantic_prerequisites,
)
from expense_approval.semantic_requests import (
    EvidenceAnchor,
    _validate_identifier,
    _validate_question_kind,
)
from expense_approval.semantic_responses import _settings_threshold
from expense_approval.settings import Settings


def _witness_chronology(connection, identifier, admitted_at):
    # These references have already been corroborated by M13. Check timestamps
    # before an opaque execution document can block the additional J2 gate.
    row = get_evaluation(connection, identifier)
    if row is None or row["completed_at"] is None:
        raise RuntimeError("Assessed execution witness is absent or unfinished.")
    completed = datetime.fromisoformat(
        _normalize_timestamp(
            datetime.fromisoformat(row["completed_at"]), "Witness completion"
        )
    )
    if admitted_at < completed:
        raise ValueError("Admission precedes its required witness completion.")


def _admit_execution(
    connection,
    *,
    evaluation_id,
    evaluation_run_id,
    target,
    question_kind,
    settings,
    admitted_at,
    retry_evaluation_id,
):
    _require_write_transaction(connection)
    if connection.text_factory is not str:
        raise ValueError("Execution admission requires standard text decoding.")
    _validate_identifier(evaluation_id)
    _validate_identifier(evaluation_run_id)
    if type(target) is not EvidenceAnchor:
        raise TypeError("Execution admission requires an EvidenceAnchor.")
    _validate_question_kind(question_kind)
    if type(settings) is not Settings:
        raise TypeError("Execution admission requires Settings.")
    thresholds = (
        _settings_threshold(settings.jev_min_confidence, "jev_min_confidence"),
        _settings_threshold(
            settings.jev_min_probability_margin, "jev_min_probability_margin"
        ),
    )
    stamp = _normalize_timestamp(admitted_at, "Admission instant")
    instant = datetime.fromisoformat(stamp)
    if retry_evaluation_id is not None:
        _validate_identifier(retry_evaluation_id)
        if retry_evaluation_id == evaluation_id:
            raise ValueError("An evaluation cannot retry itself.")
    if _one(connection, "PRAGMA foreign_keys", ())[0] != 1:
        raise ValueError("Execution admission requires foreign-key enforcement.")
    if validate_schema(connection) != 2:
        raise UnsupportedDatabaseSchema("Execution admission requires schema v2.")

    existing = get_evaluation(connection, evaluation_id)
    if existing is not None:
        history = read_execution_provenance(connection, evaluation_id=evaluation_id)
        if history.status is Status.ABSENT:
            raise ExecutionAdmissionConflict(
                "Existing evaluation has no execution admission."
            )
        if history.status is Status.UNSUPPORTED:
            raise UnsupportedExecutionProvenance(
                "Admission replay requires supported provenance."
            )
        record = history.admission
        a = record.assessment
        if (
            record.evaluation_run_id != evaluation_run_id
            or record.admitted_at != instant
            or a.target_anchor != target
            or a.question_kind != question_kind
            or (a.min_confidence, a.min_probability_margin) != thresholds
            or a.retry_evaluation_id != retry_evaluation_id
        ):
            raise ExecutionAdmissionConflict(
                "Evaluation ID identifies another admission command."
            )
        return ExecutionAdmissionResult(Outcome.ADMITTED, a, record, replayed=True)

    assessment = assess_semantic_prerequisites(
        connection,
        target=target,
        question_kind=question_kind,
        settings=settings,
        retry_evaluation_id=retry_evaluation_id,
    )
    if assessment.outcome is not PrerequisiteOutcome.ELIGIBLE:
        return ExecutionAdmissionResult(
            Outcome.BLOCKED,
            assessment,
            blocker=Blocker.PREREQUISITES_NOT_MET,
        )
    selected = (
        assessment.historical_j1.selected_evaluation_id
        if assessment.historical_j1
        else None
    )
    for identifier in (selected, retry_evaluation_id):
        if identifier is not None:
            _witness_chronology(connection, identifier, instant)
    if selected is not None:
        history = read_execution_provenance(connection, evaluation_id=selected)
        blocker = None
        if history.status is Status.UNSUPPORTED:
            blocker = Blocker.J1_EXECUTION_PROVENANCE_UNSUPPORTED
        elif (
            history.status is not Status.CAPTURED
            or history.capture.failure_code is not None
            or history.capture.disposition is not None
        ):
            blocker = Blocker.J1_EXECUTION_PROVENANCE_UNPROVEN
        else:
            # Historical capture validation uses the original thresholds, while
            # M13's retained resolution uses this command's effective settings.
            from expense_approval._semantic_execution_codec import _object

            if _object(history.capture.interpretation_json)["status"] != "INTERPRETED":
                blocker = Blocker.J1_EXECUTION_PROVENANCE_UNPROVEN
        if blocker is not None:
            return ExecutionAdmissionResult(
                Outcome.BLOCKED, assessment, blocker=blocker
            )

    claim = _one(
        connection, "SELECT * FROM claims WHERE claim_id=?", (target.claim_id,)
    )
    revision = _one(
        connection,
        "SELECT * FROM claim_revisions WHERE revision_id=?",
        (target.revision_id,),
    )
    evidence = ExecutionEvidence(
        tuple(claim[name] for name in _IDENTITY),
        date.fromisoformat(revision["invoice_date"]),
        assessment.request.selected_category,
        Decimal(revision["invoice_item_amount"]),
        Decimal(revision["requested_reimbursement"]),
        assessment.admission.original_submitted_at,
        assessment.admission.original_submission_date,
    )
    record = ExecutionAdmission(
        evaluation_id, evaluation_run_id, instant, assessment, evidence, selected
    )
    document = encode_execution_admission(record)
    request = assessment.request
    connection.execute("SAVEPOINT semantic_execution_admission")
    try:
        create_evaluation(
            connection,
            evaluation_id=evaluation_id,
            claim_id=target.claim_id,
            evidence_version=target.evidence_version,
            evaluation_run_id=evaluation_run_id,
            question_kind=question_kind,
            question_revision=request.question_revision,
            model_version=request.model_version,
            expected_status=target.status,
            expected_state_version=target.state_version,
            started_at=instant,
            input_snapshot_json=request.input_snapshot_json,
        )
        values = (
            evaluation_id,
            target.claim_id,
            target.revision_id,
            target.evidence_version,
            target.status,
            target.state_version,
            stamp,
            selected,
            retry_evaluation_id,
            document,
        )
        connection.execute(
            "INSERT INTO semantic_execution_admissions "
            "(evaluation_id,claim_id,revision_id,evidence_version,expected_status,"
            "expected_state_version,admitted_at,selected_j1_evaluation_id,retry_evaluation_id,admission_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            values,
        )
        stored = _one(
            connection,
            "SELECT * FROM semantic_execution_admissions WHERE evaluation_id=?",
            (evaluation_id,),
        )
        if stored is None or tuple(stored) != values:
            raise RuntimeError("Admission insertion did not preserve the exact record.")
        connection.execute("RELEASE SAVEPOINT semantic_execution_admission")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK TO SAVEPOINT semantic_execution_admission")
            connection.execute("RELEASE SAVEPOINT semantic_execution_admission")
        raise
    return ExecutionAdmissionResult(Outcome.ADMITTED, assessment, record)
