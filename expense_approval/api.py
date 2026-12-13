"""Local FastAPI surface; connections belong to endpoint workers."""

import os
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BeforeValidator
from starlette.exceptions import HTTPException as StarletteHTTPException

from expense_approval import api_history, api_reads
from expense_approval.api_commands import IDENTITY_CONFLICTS, install_command_routes
from expense_approval.api_history_models import ClaimHistoryView, DecisionDetailsView
from expense_approval.api_models import (
    AllowancesView,
    ClaimPage,
    CurrentClaim,
    ErrorResponse,
)
from expense_approval.claim_input import ClaimInput
from expense_approval.claim_store import list_employee_claims
from expense_approval.clock import utc_now
from expense_approval.database import (
    UnsupportedDatabaseSchema,
    connect_database,
    initialize_database,
    validate_schema,
)
from expense_approval.semantic_provider import ProviderConfigurationError
from expense_approval.settings import Settings, load_settings


class ApiStartupError(RuntimeError):
    """Safe startup failure; underlying configuration values are not displayed."""


@dataclass(frozen=True)
class ApiRuntime:
    database_path: Path
    settings: Settings
    clock: Callable[[], datetime]


def _nonblank(value: str):
    if not value.strip():
        raise ValueError("Text must be nonblank.")
    return value


EmployeeQuery = Annotated[str, AfterValidator(_nonblank), Query()]
InvoiceDateQuery = Annotated[
    date, BeforeValidator(ClaimInput.parse_invoice_date), Query()
]


def _bootstrap(database_path, environment, dotenv_path, clock):
    # No dotenv search, interpolation or mutation of process environment. An
    # explicit path enables dotenv; process/caller values always take precedence.
    supplied = dict(os.environ if environment is None else environment)
    env_file = dotenv_path if dotenv_path is not None else supplied.get("JEV_ENV_FILE")
    values = {}
    if env_file is not None:
        path = Path(env_file)
        if not path.is_file():
            raise ValueError("Configured environment file does not exist.")
        values = dict(dotenv_values(path, encoding="utf-8", interpolate=False))
        if any(value is None for value in values.values()):
            raise ValueError("Environment entries require explicit values.")
    values.update(supplied)
    settings = load_settings(values)
    path = Path(
        database_path
        if database_path is not None
        else values.get("JEV_DATABASE_PATH", "expense-approval.sqlite3")
    ).resolve()
    initialize_database(path)
    with connect_database(path) as connection:
        if validate_schema(connection) != 2:
            raise UnsupportedDatabaseSchema(
                "HTTP integration requires schema version 2."
            )
    return ApiRuntime(path, settings, clock)


@contextmanager
def _snapshot(runtime):
    # Called inside each synchronous endpoint, including creation and closing.
    # Never yield a SQLite connection from a separately scheduled dependency.
    with connect_database(runtime.database_path) as connection:
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            if connection.in_transaction:
                connection.rollback()


def _error(status, code, message):
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "message": message}}
    )


def create_app(
    *,
    database_path: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
    dotenv_path: str | Path | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> FastAPI:
    """Build without files, database connections, providers or startup work.

    Lifespan loads explicit configuration and creates/validates schema v2.
    JEV_ENV_FILE opts into dotenv; JEV_DATABASE_PATH selects the SQLite file.
    Missing provider credentials are supported. No automatic upgrade is offered.
    Tests can supply an isolated environment, database and clock.
    """
    environment = dict(environment) if environment is not None else None

    @asynccontextmanager
    async def lifespan(app):
        try:
            app.state.runtime = _bootstrap(
                database_path, environment, dotenv_path, clock
            )
        except (OSError, sqlite3.Error, ValueError, TypeError):
            raise ApiStartupError(
                "Application configuration or database startup failed."
            ) from None
        yield

    app = FastAPI(
        title="Jev Expense Reimbursement",
        version="1",
        lifespan=lifespan,
        responses={
            status: {"model": ErrorResponse}
            for status in (400, 404, 405, 409, 422, 500, 503)
        },
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        # FastAPI's default diagnostics include submitted values. Return only a
        # fixed safe message; claim evidence validation is not part of GETs.
        return _error(422, "REQUEST_VALIDATION_FAILED", "Invalid request parameters.")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        if error.status_code == 404:
            return _error(404, "NOT_FOUND", "The requested resource does not exist.")
        if error.status_code == 405:
            response = _error(
                405, "METHOD_NOT_ALLOWED", "This method is not supported."
            )
            response.headers.update(error.headers or {})
            return response
        return _error(
            error.status_code, "HTTP_ERROR", "The request could not be completed."
        )

    @app.exception_handler(Exception)
    async def application_error(request, error):
        code = getattr(error, "sqlite_errorcode", None)
        if (
            isinstance(error, sqlite3.OperationalError)
            and isinstance(code, int)
            and (code & 255)
            in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            )
        ):
            return _error(
                503, "DATABASE_BUSY", "The local database is busy; try again later."
            )
        return _error(500, "INTERNAL_ERROR", "The request could not be completed.")

    async def identity_conflict(request, error):
        return _error(
            409,
            "COMMAND_IDENTITY_CONFLICT",
            "Command identifiers conflict with recorded evidence.",
        )

    for conflict in IDENTITY_CONFLICTS:
        app.add_exception_handler(conflict, identity_conflict)

    @app.exception_handler(ProviderConfigurationError)
    async def provider_configuration(request, error):
        return _error(
            503,
            "PROVIDER_CONFIGURATION_REQUIRED",
            "Provider credentials are required for remote evaluation.",
        )

    install_command_routes(app)

    assets = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=assets), name="static")

    @app.get("/", include_in_schema=False)
    def employee_ui():
        return FileResponse(assets / "index.html")

    @app.get("/api/claims", response_model=ClaimPage)
    def claims(
        request: Request,
        employee_id: EmployeeQuery,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    ):
        with _snapshot(request.app.state.runtime) as connection:
            page = list_employee_claims(
                connection, employee_id=employee_id, limit=limit, offset=offset
            )
            return ClaimPage(
                items=[api_reads.claim_summary(row) for row in page.claims],
                limit=limit,
                offset=offset,
                next_offset=page.next_offset,
            )

    @app.get("/api/claims/{claim_id}", response_model=CurrentClaim)
    def claim(request: Request, claim_id: str):
        with _snapshot(request.app.state.runtime) as connection:
            # Check ownership/existence before projection so only a genuinely
            # absent target maps to 404; missing historical associations are 500.
            from expense_approval.claim_store import get_claim

            if get_claim(connection, claim_id) is None:
                raise HTTPException(404)
            return api_reads.current_claim(
                connection,
                claim_id=claim_id,
                settings=request.app.state.runtime.settings,
            )

    @app.get("/api/allowances", response_model=AllowancesView)
    def allowances(
        request: Request, employee_id: EmployeeQuery, invoice_date: InvoiceDateQuery
    ):
        with _snapshot(request.app.state.runtime) as connection:
            return api_reads.allowances(
                connection, employee_id=employee_id, invoice_date=invoice_date
            )

    @app.get("/api/claims/{claim_id}/history", response_model=ClaimHistoryView)
    def history(request: Request, claim_id: str):
        with _snapshot(request.app.state.runtime) as connection:
            from expense_approval.claim_store import get_claim

            if get_claim(connection, claim_id) is None:
                raise HTTPException(404)
            return api_history.history(connection, claim_id=claim_id)

    @app.get(
        "/api/claims/{claim_id}/decision-details", response_model=DecisionDetailsView
    )
    def decision_details(request: Request, claim_id: str):
        with _snapshot(request.app.state.runtime) as connection:
            from expense_approval.claim_store import get_claim

            if get_claim(connection, claim_id) is None:
                raise HTTPException(404)
            return api_history.decision_details(connection, claim_id=claim_id)

    return app
