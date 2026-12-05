"""Explicit SQLite connections and schema initialization; no claim workflows."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path

SCHEMA_VERSION = 2


class UnsupportedDatabaseSchema(ValueError):
    """The version stamp and the bounded application schema do not agree."""


def _execute_schema(connection: sqlite3.Connection, source: str) -> None:
    # executescript() may commit; retain the caller's transaction throughout DDL.
    statement = ""
    for line in source.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("The database schema contains an incomplete statement.")


def _inventory(connection: sqlite3.Connection) -> tuple:
    with _schema_cursor(connection) as cursor:
        return tuple(
            (kind, name, table, sql.replace("\r\n", "\n").strip().removesuffix(";"))
            for kind, name, table, sql in cursor.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            )
        )


@contextmanager
def _schema_cursor(connection):
    cursor = connection.cursor()
    cursor.row_factory = None
    try:
        yield cursor
    finally:
        cursor.close()


@lru_cache(maxsize=2)
def _expected_inventory(version: int) -> tuple:
    root = Path(__file__).parent
    source = (root / "schema_v1.sql").read_text(encoding="utf-8")
    if version == 2:
        source += "\n" + (root / "schema_v2_additions.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(":memory:")) as reference:
        _execute_schema(reference, source)
        return _inventory(reference)


def validate_schema(connection: sqlite3.Connection, *, execution_only=False) -> int:
    """Recognize only frozen repository DDL; never repair or change settings.

    sqlite_schema DDL includes column order/types/defaults, constraints (including
    deferrability/STRICT), index predicates and complete trigger bodies. Comparing
    it with SQLite's own reference representation also recognizes implicit keys.
    The completion guard checks its required objects without broadening legacy
    record validation to unrelated claim triggers.
    """
    if connection.text_factory is not str:
        raise ValueError("Schema recognition requires standard text decoding.")
    with _schema_cursor(connection) as cursor:
        version = cursor.execute("PRAGMA user_version").fetchone()[0]
    if version not in (1, 2):
        raise UnsupportedDatabaseSchema("Unsupported database schema version.")
    if execution_only and version == 1:
        # A stamp alone cannot prove absence of admitted evaluations. Preserve
        # legacy record behavior only after recognizing the frozen v1 inventory.
        if _inventory(connection) != _expected_inventory(1):
            raise UnsupportedDatabaseSchema(
                "Nonconforming version-1 application schema."
            )
        return version
    expected, actual = _expected_inventory(version), _inventory(connection)
    if execution_only and version == 2:
        names = {
            row[1]
            for row in expected
            if row[1].startswith(("semantic_execution_", "execution_", "admitted_"))
            or row[1] == "evaluations"
        }
        expected = tuple(row for row in expected if row[1] in names)
        actual = tuple(row for row in actual if row[1] in names)
    if actual != expected:
        raise UnsupportedDatabaseSchema("Nonconforming application schema.")
    return version


@contextmanager
def connect_database(database_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open a connection with foreign keys enabled, then always close it.

    SQL transactions are explicit. Opening a path can create an empty file;
    creating the application tables requires initialize_database().
    """
    connection = sqlite3.connect(
        database_path,
        isolation_level=None,
        autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL,
    )
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("SQLite foreign-key enforcement is unavailable.")
        yield connection
    finally:
        connection.close()


@contextmanager
def write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Own one short BEGIN IMMEDIATE transaction, including commit-time failures.

    Nested transactions are rejected. Any exception, including a deferred
    foreign-key failure at COMMIT, rolls back before propagating to the caller.
    Keep remote calls outside this context.
    """
    if connection.in_transaction:
        raise ValueError("A write transaction must not be nested.")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def initialize_database(database_path: str | Path) -> None:
    """Create v2 in an empty database; validate and preserve existing v1/v2.

    Reject unknown versions and unversioned databases containing application
    objects. No migrations or destructive rebuilding are performed.
    """
    with connect_database(database_path) as connection:
        with write_transaction(connection):
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version in (1, 2):
                validate_schema(connection)
                return
            if version != 0:
                raise UnsupportedDatabaseSchema(
                    f"Unsupported database schema version: {version}."
                )
            existing_object = connection.execute(
                "SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            if existing_object is not None:
                raise ValueError("Cannot initialize a nonempty unversioned database.")

            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            _execute_schema(connection, schema)
            connection.execute("PRAGMA user_version = 2")
            validate_schema(connection)


def upgrade_database(database_path: str | Path) -> None:
    """Own one serialized, explicit v1-to-v2 upgrade; never initialize/repair.

    A complete v2 invocation is a validated no-op. No existing record acquires
    execution provenance. DDL and the version assignment roll back together.
    """
    if not Path(database_path).is_file():
        raise ValueError("Upgrade requires an existing database.")
    with connect_database(database_path) as connection, write_transaction(connection):
        version = validate_schema(connection)
        if version == 2:
            return
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise UnsupportedDatabaseSchema("Existing foreign-key violation.")
        source = (
            Path(__file__)
            .with_name("schema_v2_additions.sql")
            .read_text(encoding="utf-8")
        )
        _execute_schema(connection, source)
        connection.execute("PRAGMA user_version = 2")
        validate_schema(connection)
