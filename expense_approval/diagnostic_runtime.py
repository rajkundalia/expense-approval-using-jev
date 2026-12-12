"""Explicit diagnostic execution and read-only, evidence-bound historical results."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from expense_approval.clock import utc_now
from expense_approval.database import write_transaction
from expense_approval.diagnostic_requests import (
    DiagnosticRequest,
    J3Provenance,
    J4Provenance,
    SemanticEvidence,
    build_j3_request,
    build_j4_request,
)
from expense_approval.diagnostic_responses import (
    DiagnosticFailure,
    DiagnosticFinding,
    interpret_diagnostic_response,
)
from expense_approval.evaluation_store import (
    _validate_stored_evaluation,
    complete_evaluation,
    create_evaluation,
    get_evaluation,
)
from expense_approval.initial_admission import _strict_json
from expense_approval.revision_context import _anchor
from expense_approval.semantic_provider import JevProvider
from expense_approval.semantic_requests import _acquire_current_evidence


class DiagnosticConflict(ValueError):
    """The stable subject identity was supplied with incompatible request material."""


class UnsupportedDiagnosticHistory(ValueError):
    """Stored diagnostic definition or provenance cannot be corroborated."""


class DiagnosticCompletion(StrEnum):
    INCOMPLETE = "INCOMPLETE"
    FINDING = "FINDING"
    FAILURE = "FAILURE"


class DiagnosticAttribution(StrEnum):
    CURRENT = "CURRENT"
    HISTORICAL_STATE = "HISTORICAL_STATE"
    HISTORICAL_EVIDENCE = "HISTORICAL_EVIDENCE"


@dataclass(frozen=True, slots=True, repr=False)
class DiagnosticRecord:
    """Completion and attribution are independent; history never erases findings.

    Request retains identity, full provenance, definition/interpreter versions and
    exact input snapshot. Finding retains original response and optional metadata.
    A provider failure has a safe failure_code; an interpreted failure has a
    controlled interpretation_failure. Neither changes the claim.
    """

    request: DiagnosticRequest
    started_at: datetime
    completed_at: datetime | None
    disposition: str | None
    attribution: DiagnosticAttribution
    completion: DiagnosticCompletion
    response_json: str | None = None
    finding: DiagnosticFinding | None = None
    failure_code: str | None = None
    interpretation_failure: DiagnosticFailure | None = None

    @property
    def evaluation_id(self):
        return self.request.evaluation_id

    @property
    def display_status(self):
        if (
            self.request.question_kind == "J3"
            and self.completion is DiagnosticCompletion.FAILURE
        ):
            return "UNAVAILABLE"
        return self.completion.value


@dataclass(frozen=True, slots=True, repr=False)
class DiagnosticAttemptResult:
    record: DiagnosticRecord
    replayed: bool


def _source_request(connection, request):
    if request.question_kind == "J3":
        return build_j3_request(
            connection,
            outcome_kind=request.provenance.outcome_kind,
            outcome_event_id=request.subject_event_id,
        )
    return build_j4_request(
        connection, response_admission_event_id=request.subject_event_id
    )


def _decode_snapshot(text):
    """Decode stored inputs, never the claim's current semantic evidence."""
    try:
        node = _strict_json(text)
        if (
            node["format"] != "jev-diagnostic-input"
            or type(node["version"]) is not int
            or node["version"] != 1
        ):
            raise ValueError
        provenance = dict(node["provenance"])
        state = node["request"]["state"]
        if node["question_kind"] == "J3":
            provenance["outcome_anchor"] = _anchor(provenance["outcome_anchor"])
            request = DiagnosticRequest(
                J3Provenance(**provenance), SemanticEvidence(**state)
            )
        elif node["question_kind"] == "J4":
            for name in (
                "accepted_anchor",
                "earlier_evidence_anchor",
                "pre_admission_anchor",
            ):
                provenance[name] = _anchor(provenance[name])
            request = DiagnosticRequest(
                J4Provenance(**provenance),
                SemanticEvidence(**state["accepted_response_evidence"]),
                SemanticEvidence(**state["earlier_evidence"]),
            )
        else:
            raise ValueError
        # Covers all fixed definitions, request projection, anchor, provenance
        # and interpreter revision; reject a changed definition, not reinterpret it.
        if request.input_snapshot_json != text:
            raise ValueError
        return request
    except (KeyError, TypeError, ValueError):
        raise UnsupportedDiagnosticHistory(
            "Diagnostic snapshot or definition is unsupported."
        ) from None


def read_diagnostic(connection, *, evaluation_id):
    """Return None or a corroborated result in the caller-owned snapshot.

    No provider/configuration access, writes or transaction ownership. Malformed
    or unsupported source history raises rather than yielding an attested result.
    Database and unexpected internal failures propagate.
    """
    if not connection.in_transaction:
        raise ValueError("Diagnostic reads require a caller-owned snapshot.")
    row = get_evaluation(connection, evaluation_id)
    if row is None:
        return None
    _validate_stored_evaluation(row)
    request = _decode_snapshot(row["input_snapshot_json"])
    expected = dict(
        evaluation_id=request.evaluation_id,
        evaluation_run_id=request.evaluation_run_id,
        claim_id=request.anchor.claim_id,
        evidence_version=request.anchor.evidence_version,
        expected_status=request.anchor.status,
        expected_state_version=request.anchor.state_version,
        model_version=request.model_version,
        question_kind=request.question_kind,
        question_revision=request.question_revision,
    )
    if any(row[key] != value for key, value in expected.items()):
        raise UnsupportedDiagnosticHistory("Diagnostic metadata contradicts its input.")
    # Source builders read only the explicitly named immutable historical records.
    corroborated = _source_request(connection, request)
    if corroborated.input_snapshot_json != request.input_snapshot_json:
        raise UnsupportedDiagnosticHistory(
            "Diagnostic provenance does not match its source."
        )
    current = _acquire_current_evidence(
        connection, claim_id=request.anchor.claim_id
    ).anchor
    attribution = (
        DiagnosticAttribution.CURRENT
        if current == request.anchor
        else DiagnosticAttribution.HISTORICAL_STATE
        if (current.revision_id, current.evidence_version)
        == (request.anchor.revision_id, request.anchor.evidence_version)
        else DiagnosticAttribution.HISTORICAL_EVIDENCE
    )
    response = row["response_json"]
    finding = failure = code = None
    completion = DiagnosticCompletion.INCOMPLETE
    if row["completed_at"] is not None:
        if row["write_disposition"] not in ("DIAGNOSTIC", "STALE"):
            raise UnsupportedDiagnosticHistory("Unsupported diagnostic disposition.")
        if row["error_json"] is not None:
            code = json.loads(row["error_json"])["code"]
            completion = DiagnosticCompletion.FAILURE
        else:
            interpreted = interpret_diagnostic_response(
                request=request, response_json=response
            )
            if type(interpreted) is DiagnosticFailure:
                failure, completion = interpreted, DiagnosticCompletion.FAILURE
            else:
                finding, completion = interpreted, DiagnosticCompletion.FINDING
    return DiagnosticRecord(
        request,
        datetime.fromisoformat(row["started_at"]),
        datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None,
        row["write_disposition"],
        attribution,
        completion,
        response,
        finding,
        code,
        failure,
    )


def execute_diagnostic_attempt(
    connection, *, request, settings, started_at, clock=utc_now
):
    """Own creation/capture transactions around one explicit provider invocation.

    Only a new committed row permits dispatch. Replay resolves stored identity
    before current eligibility and preserves original timestamps/inputs. Pending
    rows never resume; caller transactions and implicit-transaction connections
    are rejected. Replay needs no provider preparation. Fresh configuration is
    prepared before creation, with a second locked lookup covering that interval.
    """
    if type(request) is not DiagnosticRequest:
        raise TypeError("Request must be a DiagnosticRequest.")
    if (
        connection.in_transaction
        or connection.autocommit != sqlite3.LEGACY_TRANSACTION_CONTROL
        or connection.isolation_level is not None
    ):
        raise ValueError(
            "Diagnostic runtime requires an unnested explicit-transaction connection."
        )
    with write_transaction(connection):
        existing = read_diagnostic(connection, evaluation_id=request.evaluation_id)
        if existing is not None:
            if existing.request.input_snapshot_json != request.input_snapshot_json:
                raise DiagnosticConflict(
                    "Diagnostic subject identifies different input or provenance."
                )
            return DiagnosticAttemptResult(existing, True)
    with JevProvider(settings) as provider:
        with write_transaction(connection):
            existing = read_diagnostic(connection, evaluation_id=request.evaluation_id)
            if existing is not None:
                if existing.request.input_snapshot_json != request.input_snapshot_json:
                    raise DiagnosticConflict(
                        "Diagnostic subject identifies different input or provenance."
                    )
                return DiagnosticAttemptResult(existing, True)
            corroborated = _source_request(connection, request)
            if corroborated.input_snapshot_json != request.input_snapshot_json:
                raise DiagnosticConflict(
                    "Supplied diagnostic does not match its subject."
                )
            create_evaluation(
                connection,
                evaluation_id=request.evaluation_id,
                evaluation_run_id=request.evaluation_run_id,
                claim_id=request.anchor.claim_id,
                evidence_version=request.anchor.evidence_version,
                question_kind=request.question_kind,
                question_revision=request.question_revision,
                model_version=request.model_version,
                expected_status=request.anchor.status,
                expected_state_version=request.anchor.state_version,
                started_at=started_at,
                input_snapshot_json=request.input_snapshot_json,
            )
        observed = provider.invoke(request)
        response, code = observed.response_json, observed.failure_code
        if response is not None:
            # Parseable but incompatible semantic responses retain their original
            # text and become interpretation failures on read. Only responses
            # outside the existing JSON storage contract use INVALID_RESPONSE.
            from expense_approval.evaluation_store import _validate_json_object

            try:
                _validate_json_object(response, "Diagnostic response")
            except ValueError:
                response, code = None, "INVALID_RESPONSE"
        with write_transaction(connection):
            complete_evaluation(
                connection,
                evaluation_id=request.evaluation_id,
                claim_id=request.anchor.claim_id,
                completed_at=clock(),
                response_json=response,
                failure_code=code,
            )
            result = read_diagnostic(connection, evaluation_id=request.evaluation_id)
        return DiagnosticAttemptResult(result, False)
