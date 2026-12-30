"""Data contracts, statuses, and legal state transitions."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RunStatus(str, Enum):
    queued = "queued"
    running = "running"
    waiting_approval = "waiting_approval"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    needs_review = "needs_review"


TERMINAL_STATUSES = frozenset(
    {
        RunStatus.succeeded,
        RunStatus.failed,
        RunStatus.cancelled,
        RunStatus.needs_review,
    }
)

ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.queued: frozenset(
        {RunStatus.running, RunStatus.cancelled, RunStatus.needs_review}
    ),
    RunStatus.running: frozenset(
        {
            RunStatus.waiting_approval,
            RunStatus.succeeded,
            RunStatus.failed,
            RunStatus.cancelled,
            RunStatus.needs_review,
        }
    ),
    RunStatus.waiting_approval: frozenset(
        {RunStatus.queued, RunStatus.cancelled, RunStatus.needs_review}
    ),
    RunStatus.succeeded: frozenset(),
    RunStatus.failed: frozenset(),
    RunStatus.cancelled: frozenset(),
    RunStatus.needs_review: frozenset(),
}


class ApprovalStatus(str, Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    stale = "stale"
    cancelled = "cancelled"


class ToolError(BaseModel):
    type: str
    message: str
    retryable: bool = False
    details: Any = None
    attempt: int | None = None


class ToolOutcome(BaseModel):
    ok: bool
    tool: str
    tool_call_id: str
    data: Any = None
    error: ToolError | None = None
    attempts: int = 0
    duration_ms: int = 0


class RunRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_id: str
    session_id: str
    status: RunStatus
    mode: str
    question_summary: str
    final_answer: str | None = None
    terminal_reason: str | None = None
    error: dict[str, Any] | None = None
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None
    event_seq: int = 0


class EventRecord(BaseModel):
    run_id: str
    seq: int
    event_id: str
    type: str
    timestamp: str
    duration_ms: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ApprovalRecord(BaseModel):
    approval_id: str
    run_id: str
    tool_call_id: str
    tool_name: str
    args_sha256: str
    args_json: str
    args_preview: dict[str, Any]
    data_version: str
    idempotency_key: str
    status: ApprovalStatus
    created_at: str
    decided_at: str | None = None
    decided_by: str | None = None


class ArtifactRecord(BaseModel):
    idempotency_key: str
    run_id: str
    tool_call_id: str
    path: str
    content_sha256: str
    size_bytes: int
    status: str
    created_at: str
    updated_at: str


class ApprovalClaim(BaseModel):
    outcome: str
    approval_id: str
    run_id: str
    run_status: RunStatus
    message: str


def can_transition(current: RunStatus, target: RunStatus) -> bool:
    return target in ALLOWED_TRANSITIONS[current]
