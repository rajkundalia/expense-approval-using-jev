"""Task-local historical proof boundaries shared by both application families.

Flat subject comparison does not traverse authority. Dependency readers use the
exclusive state ceiling even when a nested public reader starts its own walk.
"""

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator


@dataclass(frozen=True, slots=True)
class _ProofFrame:
    connection: sqlite3.Connection
    claim_id: str
    context_id: str
    state_version: int


_FRAMES: ContextVar[tuple[_ProofFrame, ...]] = ContextVar(
    "application_origin_frames", default=()
)
_EXECUTIONS: ContextVar[tuple[tuple[sqlite3.Connection, str], ...]] = ContextVar(
    "application_origin_executions", default=()
)


def check_context_dependency(connection: sqlite3.Connection, event, envelope) -> None:
    """Check independently readable coordinates before following a dependency."""
    for frame in _FRAMES.get():
        if frame.connection is not connection:
            continue
        if event["claim_id"] != frame.claim_id:
            raise ValueError("Historical proof follows a wrong-owner context.")
        if event["event_id"] == frame.context_id:
            raise ValueError("Historical proof reenters its emitted subject.")
        if type(envelope) is dict:
            anchor = envelope.get("anchor")
            if type(anchor) is dict and type(anchor.get("state_version")) is int:
                if anchor["state_version"] >= frame.state_version:
                    raise ValueError(
                        "Historical proof follows a same-state or forward context."
                    )


def check_execution_dependency(connection: sqlite3.Connection, evaluation) -> None:
    """An opaque admission cannot conceal independently readable forward coordinates."""
    for frame in _FRAMES.get():
        if frame.connection is not connection:
            continue
        if evaluation["claim_id"] != frame.claim_id:
            raise ValueError("Historical proof follows a wrong-owner evaluation.")
        state_version = evaluation["expected_state_version"]
        if type(state_version) is int and state_version >= frame.state_version:
            raise ValueError(
                "Historical proof follows a same-state or forward evaluation."
            )


@contextmanager
def origin_frame(connection: sqlite3.Connection, event, context) -> Iterator[None]:
    anchor = context.state.anchor
    check_context_dependency(
        connection, event, {"anchor": {"state_version": anchor.state_version}}
    )
    frame = _ProofFrame(
        connection, anchor.claim_id, event["event_id"], anchor.state_version
    )
    token = _FRAMES.set((*_FRAMES.get(), frame))
    try:
        yield
    finally:
        _FRAMES.reset(token)


@contextmanager
def execution_frame(
    connection: sqlite3.Connection, evaluation_id: str
) -> Iterator[None]:
    key = (connection, evaluation_id)
    if key in _EXECUTIONS.get():
        raise ValueError("Circular historical execution proof.")
    token = _EXECUTIONS.set((*_EXECUTIONS.get(), key))
    try:
        yield
    finally:
        _EXECUTIONS.reset(token)


def verify_recovery_origin(connection: sqlite3.Connection, event, context) -> None:
    """Keep J1 proofs; Slice 1 deliberately grants no J2 recovery origin."""
    from expense_approval._j1_application_origin import _verify_recovery_origin
    from expense_approval.initial_admission import _one
    from expense_approval.semantic_requests import UnsupportedClaimEvidence

    source = _one(
        connection,
        "SELECT question_kind FROM evaluations WHERE evaluation_id=?",
        (event["evaluation_id"],),
    )
    if source is not None and source[0] == "J2":
        # J2 issuers are still inspected for contradictions by the mandatory hook.
        raise UnsupportedClaimEvidence(
            "J2 awaiting-recovery origins are unavailable in Slice 1."
        )
    _verify_recovery_origin(connection, event, context)
