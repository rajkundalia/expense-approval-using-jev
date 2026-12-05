"""Bounded schema upgrade, preservation and the early completion guard."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_database import insert_claim, insert_evaluation

import expense_approval.database as database
from expense_approval.database import (
    UnsupportedDatabaseSchema,
    connect_database,
    initialize_database,
    upgrade_database,
    validate_schema,
    write_transaction,
)
from expense_approval.evaluation_store import complete_evaluation
from expense_approval.semantic_execution import ExecutionCompletionRequired

TIME = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)


def v1(path):
    with connect_database(path) as c, write_transaction(c):
        database._execute_schema(
            c,
            Path(database.__file__)
            .with_name("schema_v1.sql")
            .read_text(encoding="utf-8"),
        )
        c.execute("PRAGMA user_version=1")
        insert_claim(c)
        insert_evaluation(c)


def inventory(c):
    return c.execute(
        "SELECT type,name,sql FROM sqlite_schema ORDER BY type,name"
    ).fetchall()


def complete(c):
    return complete_evaluation(
        c,
        evaluation_id="evaluation-claim-1",
        claim_id="claim-1",
        completed_at=TIME,
        response_json="{}",
        failure_code=None,
    )


def test_v1_initialization_preserves_and_upgrade_is_additive(tmp_path):
    path = tmp_path / "v1.sqlite3"
    v1(path)
    with connect_database(path) as c:
        before, rows = inventory(c), c.execute("SELECT * FROM evaluations").fetchall()
    initialize_database(path)
    with connect_database(path) as c:
        assert validate_schema(c) == 1 and inventory(c) == before
    upgrade_database(path)
    with connect_database(path) as c:
        assert validate_schema(c) == 2
        assert c.execute("SELECT * FROM evaluations").fetchall() == rows
        assert c.execute("SELECT * FROM semantic_execution_admissions").fetchall() == []
        migrated = inventory(c)
    upgrade_database(path)
    initialize_database(path)
    with connect_database(path) as c:
        assert inventory(c) == migrated
        assert c.execute("SELECT * FROM evaluations").fetchall() == rows


@pytest.mark.parametrize("operation", [initialize_database, upgrade_database])
@pytest.mark.parametrize(
    "damage",
    [
        "DROP TRIGGER execution_captures_no_update",
        "DROP TABLE semantic_execution_captures",
        "CREATE TABLE unexpected(value TEXT)",
        "PRAGMA user_version=7",
    ],
)
def test_nonconforming_v2_is_never_repaired(tmp_path, operation, damage):
    path = tmp_path / "broken.sqlite3"
    initialize_database(path)
    with connect_database(path) as c:
        c.execute(damage)
        before, version = inventory(c), c.execute("PRAGMA user_version").fetchone()
    with pytest.raises(UnsupportedDatabaseSchema):
        operation(path)
    with connect_database(path) as c:
        assert inventory(c) == before
        assert c.execute("PRAGMA user_version").fetchone() == version


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TRIGGER events_no_update",
        "CREATE TABLE semantic_execution_admissions(evaluation_id TEXT)",
        "CREATE INDEX extra ON evaluations(started_at)",
    ],
)
def test_nonconforming_v1_rejected(tmp_path, damage):
    path = tmp_path / "v1.sqlite3"
    v1(path)
    with connect_database(path) as c:
        c.execute(damage)
    with pytest.raises(UnsupportedDatabaseSchema):
        upgrade_database(path)


def test_upgrade_requires_existing_versioned_database(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError):
        upgrade_database(path)
    assert not path.exists()
    with connect_database(path):
        pass
    with pytest.raises(UnsupportedDatabaseSchema):
        upgrade_database(path)


@pytest.mark.parametrize("point", ["ddl", "validation", "commit"])
def test_upgrade_failure_rolls_back_objects_version_and_data(
    tmp_path, monkeypatch, point
):
    path = tmp_path / "rollback.sqlite3"
    v1(path)
    with connect_database(path) as c:
        before, rows = inventory(c), c.execute("SELECT * FROM evaluations").fetchall()
    execute, validate = database._execute_schema, database.validate_schema
    error = RuntimeError("injected upgrade failure")

    def failing_execute(c, source):
        execute(c, source)
        if point == "ddl":
            raise error
        if point == "commit":
            c.execute("PRAGMA defer_foreign_keys=ON")
            c.execute(
                "INSERT INTO semantic_execution_captures VALUES ('absent','absent','t','{}')"
            )

    def failing_validate(c, **kwargs):
        result = validate(c, **kwargs)
        if point == "validation" and result == 2:
            raise error
        return result

    monkeypatch.setattr(database, "_execute_schema", failing_execute)
    monkeypatch.setattr(database, "validate_schema", failing_validate)
    with pytest.raises((RuntimeError, sqlite3.IntegrityError)) as caught:
        upgrade_database(path)
    if point != "commit":
        assert caught.value is error
    with connect_database(path) as c:
        assert inventory(c) == before
        assert c.execute("PRAGMA user_version").fetchone() == (1,)
        assert c.execute("SELECT * FROM evaluations").fetchall() == rows


def test_concurrent_upgrade_serializes(tmp_path):
    path = tmp_path / "concurrent.sqlite3"
    v1(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(upgrade_database, [path, path]))
    with connect_database(path) as c:
        assert validate_schema(c) == 2


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_completion_and_replay_preserved(tmp_path, version):
    path = tmp_path / "legacy.sqlite3"
    v1(path)
    if version == 2:
        upgrade_database(path)
    with connect_database(path) as c, write_transaction(c):
        result = complete(c)
        assert dict(complete(c)) == dict(result)


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("document", ["{}", '{"format":"future","version":8}'])
def test_admitted_rejects_legacy_completion_even_replay(tmp_path, completed, document):
    path = tmp_path / "guard.sqlite3"
    initialize_database(path)
    with connect_database(path) as c, write_transaction(c):
        insert_claim(c)
        insert_evaluation(c)
        if completed:
            complete(c)
        c.execute(
            "INSERT INTO semantic_execution_admissions VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "evaluation-claim-1",
                "claim-1",
                "revision-claim-1",
                1,
                None,
                1,
                TIME.isoformat(),
                None,
                None,
                document,
            ),
        )
        before = c.total_changes
        with pytest.raises(ExecutionCompletionRequired):
            complete(c)
        assert c.total_changes == before


def test_missing_provenance_table_fails_closed(tmp_path):
    path = tmp_path / "broken.sqlite3"
    initialize_database(path)
    with connect_database(path) as c, write_transaction(c):
        insert_claim(c)
        insert_evaluation(c)
        c.execute("DROP TABLE semantic_execution_admissions")
        with pytest.raises(UnsupportedDatabaseSchema):
            complete(c)


@pytest.mark.parametrize("completed", [False, True])
def test_misleading_v1_stamp_cannot_hide_admission_from_completion(tmp_path, completed):
    path = tmp_path / "misstamped.sqlite3"
    initialize_database(path)
    with connect_database(path) as c, write_transaction(c):
        insert_claim(c)
        insert_evaluation(c)
        if completed:
            complete(c)
        c.execute(
            "INSERT INTO semantic_execution_admissions VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "evaluation-claim-1",
                "claim-1",
                "revision-claim-1",
                1,
                None,
                1,
                TIME.isoformat(),
                None,
                None,
                "{}",
            ),
        )
        c.execute("PRAGMA user_version=1")
        before = c.total_changes
        evaluation = c.execute("SELECT * FROM evaluations").fetchall()
        with pytest.raises(UnsupportedDatabaseSchema):
            complete(c)
        assert c.total_changes == before
        assert c.execute("SELECT * FROM evaluations").fetchall() == evaluation


def test_foreign_key_violation_rejects_upgrade(tmp_path):
    path = tmp_path / "foreign.sqlite3"
    v1(path)
    with sqlite3.connect(path) as c:
        c.execute(
            "UPDATE claims SET status='NEED_INFO',outstanding_question_event_id='missing'"
        )
    with pytest.raises(UnsupportedDatabaseSchema):
        upgrade_database(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize(
    "old,new",
    [
        ("invoice_line_number TEXT NOT NULL", "invoice_line_number ANY NOT NULL"),
        ("DEFAULT 0", "DEFAULT 1"),
        ("DEFERRABLE INITIALLY DEFERRED", "DEFERRABLE INITIALLY IMMEDIATE"),
        ("WHERE status IS NULL OR status IN", "WHERE status IN"),
        ("Revision history is immutable.", "Altered trigger body."),
        ("requested_reimbursement TEXT,", "requested_reimbursement ANY,"),
    ],
)
def test_schema_recognition_checks_constraints_columns_predicates_and_bodies(
    tmp_path, version, old, new
):
    path = tmp_path / "altered.sqlite3"
    name = "schema_v1.sql" if version == 1 else "schema.sql"
    source = Path(database.__file__).with_name(name).read_text(encoding="utf-8")
    assert old in source
    with connect_database(path) as c, write_transaction(c):
        database._execute_schema(c, source.replace(old, new))
        c.execute(f"PRAGMA user_version={version}")
    with pytest.raises(UnsupportedDatabaseSchema):
        initialize_database(path)
    with pytest.raises(UnsupportedDatabaseSchema):
        upgrade_database(path)
