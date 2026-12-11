"""Runtime transaction and dispatch wiring; existing APIs own business rules."""

from datetime import timedelta

import pytest
from test_revision_context import NOW
from test_semantic_prerequisite_reader import admit, anchor
from test_semantic_prerequisite_retry import response

from expense_approval import semantic_runtime as runtime
from expense_approval.database import (
    connect_database,
    initialize_database,
    write_transaction,
)
from expense_approval.evaluation_store import get_evaluation
from expense_approval.semantic_execution import (
    ExecutionAdmissionOutcome,
    ExecutionProvenanceStatus,
    admit_semantic_execution,
    read_execution_provenance,
)
from expense_approval.semantic_provider import ProviderResult
from expense_approval.settings import Settings

SETTINGS = Settings(openrouter_api_key="synthetic-runtime-key")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "runtime.sqlite3"
    initialize_database(path)
    with connect_database(path) as connection:
        initial = admit(connection)
        yield (
            path,
            connection,
            dict(
                evaluation_id="execution",
                evaluation_run_id="run",
                target=anchor(connection, initial.claim_id),
                question_kind="J1",
                settings=SETTINGS,
                admitted_at=NOW + timedelta(seconds=10),
            ),
        )


@pytest.fixture
def provider(monkeypatch):
    class ControlledProvider:
        calls = []
        closed = 0

        def __init__(self, settings):
            self.settings = settings

        def __enter__(self):
            return self

        def __exit__(self, *args):
            type(self).closed += 1

        def invoke(self, request):
            self.calls.append(request)
            return self.respond(request)

        @staticmethod
        def respond(request):
            return ProviderResult(response_json=response(request))

    monkeypatch.setattr(runtime, "JevProvider", ControlledProvider)
    return ControlledProvider


def run(connection, command, **changes):
    return runtime.execute_semantic_attempt(
        connection,
        clock=lambda: NOW + timedelta(seconds=40),
        **(command | changes),
    )


def history(path, identifier="execution"):
    with connect_database(path) as reader, write_transaction(reader):
        return read_execution_provenance(reader, evaluation_id=identifier)


def test_committed_boundaries_and_completed_replay(database, provider):
    path, connection, command = database
    claim_before = tuple(
        connection.execute(
            "SELECT * FROM claims WHERE claim_id=?", (command["target"].claim_id,)
        ).fetchone()
    )

    def observe(request):
        assert not connection.in_transaction
        saved = history(path)  # Separate writer can acquire the lock and see admission.
        assert saved.status is ExecutionProvenanceStatus.ADMITTED_ONLY
        assert request == saved.admission.assessment.request
        return ProviderResult(response_json=response(request))

    provider.respond = staticmethod(observe)
    result = run(connection, command)
    assert result.admission_result.outcome is ExecutionAdmissionOutcome.ADMITTED
    assert not result.admission_result.replayed
    assert result.capture == history(path).capture
    assert result.capture.completed_at == NOW + timedelta(seconds=40)
    assert result.capture.response_json == response(provider.calls[0])
    assert result.capture.interpretation_json is not None
    assert not connection.in_transaction
    assert (
        tuple(
            connection.execute(
                "SELECT * FROM claims WHERE claim_id=?", (command["target"].claim_id,)
            ).fetchone()
        )
        == claim_before
    )  # Runtime does not apply an outcome.

    replay = run(connection, command)
    assert replay.admission_result.replayed
    assert replay.capture == result.capture
    assert len(provider.calls) == 1
    assert provider.closed == 2


def test_rejects_caller_transaction_without_touching_it(database, monkeypatch):
    _, connection, command = database

    def unexpected_provider(settings):
        pytest.fail("Caller transaction must be rejected before client preparation")

    monkeypatch.setattr(runtime, "JevProvider", unexpected_provider)
    connection.execute("CREATE TEMP TABLE caller_work (value)")
    connection.execute("SAVEPOINT caller")
    connection.execute("INSERT INTO caller_work VALUES ('uncommitted')")
    with pytest.raises(ValueError, match="nesting"):
        run(connection, command)
    assert connection.in_transaction
    assert (
        connection.execute("SELECT value FROM caller_work").fetchone()[0]
        == "uncommitted"
    )
    connection.execute("ROLLBACK TO caller")
    assert connection.execute("SELECT count(*) FROM caller_work").fetchone()[0] == 0
    connection.execute("RELEASE caller")


@pytest.mark.parametrize("convention", ["implicit", "autocommit"])
def test_rejects_incompatible_connection_settings(database, monkeypatch, convention):
    _, connection, command = database

    def unexpected_provider(settings):
        pytest.fail("Invalid connection must be rejected before client preparation")

    monkeypatch.setattr(runtime, "JevProvider", unexpected_provider)
    if convention == "implicit":
        connection.isolation_level = "DEFERRED"
    else:
        connection.autocommit = True
    before = (connection.isolation_level, connection.autocommit)
    with pytest.raises(ValueError, match="explicit-transaction"):
        run(connection, command)
    assert (connection.isolation_level, connection.autocommit) == before
    assert not connection.in_transaction


def test_local_configuration_failure_precedes_admission(database):
    path, connection, command = database
    with pytest.raises(ValueError, match="OpenRouter API key"):
        run(connection, command, settings=Settings())
    assert get_evaluation(connection, command["evaluation_id"]) is None
    assert not connection.in_transaction


def test_blocked_and_admission_only_replay_never_dispatch(database, provider):
    path, connection, command = database
    blocked = run(connection, command, question_kind="J2")
    assert blocked.admission_result.outcome is ExecutionAdmissionOutcome.BLOCKED
    assert blocked.capture is None
    assert get_evaluation(connection, command["evaluation_id"]) is None

    with write_transaction(connection):
        admit_semantic_execution(connection, **command)
    replay = run(connection, command)
    assert replay.admission_result.replayed
    assert replay.capture is None
    assert history(path).status is ExecutionProvenanceStatus.ADMITTED_ONLY
    assert provider.calls == []


def test_controlled_failure_and_explicit_named_retry(database, provider):
    path, connection, command = database
    provider.respond = staticmethod(lambda _: ProviderResult(failure_code="TIMEOUT"))
    failed = run(connection, command)
    assert failed.capture.failure_code == "TIMEOUT"
    assert failed.capture.response_json is None
    assert failed.capture == history(path).capture

    provider.respond = staticmethod(
        lambda request: ProviderResult(response_json=response(request))
    )
    retry = run(
        connection,
        command,
        evaluation_id="retry",
        admitted_at=NOW + timedelta(seconds=40),
        retry_evaluation_id=command["evaluation_id"],
    )
    assert (
        retry.admission_result.admission.assessment.retry_evaluation_id == "execution"
    )
    assert retry.capture.failure_code is None
    assert retry.capture == history(path, "retry").capture
    assert len(provider.calls) == 2


@pytest.mark.parametrize("stage", ["provider", "capture"])
def test_unexpected_failure_leaves_admission_without_redispatch(
    database, provider, monkeypatch, stage
):
    path, connection, command = database
    error = RuntimeError("injected failure")

    if stage == "provider":

        def fail(request):
            raise error

        provider.respond = staticmethod(fail)
    else:
        capture = runtime.capture_semantic_completion

        def fail(*args, **kwargs):
            capture(*args, **kwargs)
            raise error  # Roll back even a fully written provisional capture.

        monkeypatch.setattr(runtime, "capture_semantic_completion", fail)

    with pytest.raises(RuntimeError) as caught:
        run(connection, command)
    assert caught.value is error
    assert not connection.in_transaction
    assert history(path).status is ExecutionProvenanceStatus.ADMITTED_ONLY
    replay = run(connection, command)
    assert replay.admission_result.replayed
    assert replay.capture is None
    assert len(provider.calls) == 1
