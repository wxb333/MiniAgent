"""SQLite authority for business state, events, approvals, checkpoints and writes."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .errors import ApprovalConflictError, RunTransitionError
from .models import (
    ALLOWED_TRANSITIONS,
    ApprovalClaim,
    ApprovalRecord,
    ApprovalStatus,
    ArtifactRecord,
    EventRecord,
    RunRecord,
    RunStatus,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    question_summary TEXT NOT NULL,
    final_answer TEXT,
    terminal_reason TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    event_seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    ts TEXT NOT NULL,
    duration_ms INTEGER,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    args_sha256 TEXT NOT NULL,
    args_json TEXT NOT NULL,
    args_preview_json TEXT NOT NULL,
    data_version TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    UNIQUE (run_id, tool_call_id)
);
CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals(run_id, created_at);
CREATE TABLE IF NOT EXISTS checkpoints (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    state_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    upstream_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    idempotency_key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    tool_call_id TEXT NOT NULL,
    path TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (run_id, tool_call_id)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=15,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    @staticmethod
    def _run(row: sqlite3.Row | None) -> RunRecord | None:
        if row is None:
            return None
        data = dict(row)
        if data.get("error_json"):
            try:
                data["error"] = json.loads(data["error_json"])
            except json.JSONDecodeError:
                data["error"] = {"type": "corrupt_error_record"}
        data.pop("error_json", None)
        return RunRecord.model_validate(data)

    @staticmethod
    def _event(row: sqlite3.Row) -> EventRecord:
        data = dict(row)
        try:
            payload = json.loads(data.pop("payload_json"))
        except (json.JSONDecodeError, TypeError):
            payload = {"_corrupt": True}
        return EventRecord(
            run_id=data["run_id"],
            seq=data["seq"],
            event_id=f"{data['run_id']}:{data['seq']}",
            type=data["type"],
            timestamp=data["ts"],
            duration_ms=data.get("duration_ms"),
            payload=payload,
        )

    @staticmethod
    def _approval(row: sqlite3.Row) -> ApprovalRecord:
        data = dict(row)
        try:
            preview = json.loads(data.pop("args_preview_json"))
        except (json.JSONDecodeError, TypeError):
            preview = {"_corrupt": True}
        return ApprovalRecord(
            approval_id=data["approval_id"],
            run_id=data["run_id"],
            tool_call_id=data["tool_call_id"],
            tool_name=data["tool_name"],
            args_sha256=data["args_sha256"],
            args_json=data["args_json"],
            args_preview=preview,
            data_version=data["data_version"],
            idempotency_key=data["idempotency_key"],
            status=ApprovalStatus(data["status"]),
            created_at=data["created_at"],
            decided_at=data.get("decided_at"),
            decided_by=data.get("decided_by"),
        )

    @staticmethod
    def _artifact(row: sqlite3.Row) -> ArtifactRecord:
        return ArtifactRecord.model_validate(dict(row))

    def _append_event_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        ts: str | None = None,
        duration_ms: int | None = None,
    ) -> EventRecord:
        conn.execute(
            "UPDATE runs SET event_seq = event_seq + 1 WHERE run_id = ?",
            (run_id,),
        )
        seq_row = conn.execute(
            "SELECT event_seq FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if seq_row is None:
            raise KeyError(run_id)
        seq = int(seq_row["event_seq"])
        timestamp = ts or now_iso()
        conn.execute(
            "INSERT INTO events(run_id, seq, type, ts, duration_ms, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                run_id,
                seq,
                event_type,
                timestamp,
                duration_ms,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
            ),
        )
        return EventRecord(
            run_id=run_id,
            seq=seq,
            event_id=f"{run_id}:{seq}",
            type=event_type,
            timestamp=timestamp,
            duration_ms=duration_ms,
            payload=payload or {},
        )

    def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        duration_ms: int | None = None,
    ) -> EventRecord:
        with self._write() as conn:
            return self._append_event_tx(
                conn, run_id, event_type, payload, duration_ms=duration_ms
            )

    def create_run(
        self,
        *,
        run_id: str,
        session_id: str,
        mode: str,
        question_summary: str,
        session_title: str = "",
    ) -> RunRecord:
        now = now_iso()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO sessions(session_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
                "updated_at=excluded.updated_at, "
                "title=CASE WHEN sessions.title='' THEN excluded.title ELSE sessions.title END",
                (session_id, session_title[:80] or "新会话", now, now),
            )
            conn.execute(
                "INSERT INTO runs(run_id, session_id, status, mode, question_summary, "
                "created_at, updated_at, event_seq) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    run_id,
                    session_id,
                    RunStatus.queued.value,
                    mode,
                    question_summary[:160],
                    now,
                    now,
                ),
            )
            self._append_event_tx(
                conn,
                run_id,
                "run_queued",
                {"mode": mode, "session_id": session_id},
                ts=now,
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        result = self._run(row)
        assert result is not None
        return result

    def get_run(self, run_id: str) -> RunRecord | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self._run(row)

    def list_runs(
        self, *, session_id: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[RunRecord]:
        with self._read() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE session_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (session_id, limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
        return [record for row in rows if (record := self._run(row)) is not None]

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT s.session_id, s.title, s.created_at, s.updated_at, "
                "(SELECT COUNT(*) FROM runs r WHERE r.session_id=s.session_id) AS run_count "
                "FROM sessions s ORDER BY s.updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def transition(
        self,
        run_id: str,
        target: RunStatus,
        *,
        allowed_from: set[RunStatus] | frozenset[RunStatus] | None = None,
        terminal_reason: str | None = None,
        error: dict[str, Any] | None = None,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
        final_answer: str | None = None,
    ) -> bool:
        """Compare-and-set a legal status transition, optionally with one event."""
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                return False
            current = RunStatus(row["status"])
            if allowed_from is not None and current not in allowed_from:
                return False
            if target not in ALLOWED_TRANSITIONS[current]:
                raise RunTransitionError(
                    f"非法状态迁移：{current.value} → {target.value}（{run_id}）"
                )
            fields: dict[str, Any] = {"status": target.value, "updated_at": now}
            if target == RunStatus.running and current == RunStatus.queued:
                fields["started_at"] = now
            if target in {
                RunStatus.succeeded,
                RunStatus.failed,
                RunStatus.cancelled,
                RunStatus.needs_review,
            }:
                fields["finished_at"] = now
            if terminal_reason is not None:
                fields["terminal_reason"] = terminal_reason
            if error is not None:
                fields["error_json"] = json.dumps(error, ensure_ascii=False, default=str)
            if final_answer is not None:
                fields["final_answer"] = final_answer
            assignments = ", ".join(f"{key}=?" for key in fields)
            updated = conn.execute(
                f"UPDATE runs SET {assignments} WHERE run_id=? AND status=?",
                (*fields.values(), run_id, current.value),
            )
            if updated.rowcount != 1:
                return False
            if event_type:
                self._append_event_tx(
                    conn, run_id, event_type, event_payload, ts=now
                )
        return True

    def claim_run_for_execution(self, run_id: str) -> bool:
        """Atomically move queued -> running; only one caller can win."""
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None or row["status"] != RunStatus.queued.value:
                return False
            updated = conn.execute(
                "UPDATE runs SET status=?, updated_at=?, "
                "started_at=COALESCE(started_at, ?) WHERE run_id=? AND status=?",
                (
                    RunStatus.running.value,
                    now,
                    now,
                    run_id,
                    RunStatus.queued.value,
                ),
            )
            if updated.rowcount != 1:
                return False
            self._append_event_tx(conn, run_id, "run_started", {"status": "running"}, ts=now)
        return True

    def save_checkpoint(
        self, run_id: str, state_json: str, upstream_version: str
    ) -> int:
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT version FROM checkpoints WHERE run_id=?", (run_id,)
            ).fetchone()
            version = (int(row["version"]) + 1) if row else 1
            conn.execute(
                "INSERT INTO checkpoints(run_id, state_json, version, upstream_version, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET state_json=excluded.state_json, "
                "version=excluded.version, upstream_version=excluded.upstream_version, "
                "updated_at=excluded.updated_at",
                (run_id, state_json, version, upstream_version, now, now),
            )
        return version

    def load_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM checkpoints WHERE run_id=?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def suspend_for_approval(
        self,
        *,
        run_id: str,
        state_json: str,
        upstream_version: str,
        approval_id: str,
        tool_call_id: str,
        tool_name: str,
        args_sha256: str,
        args_json: str,
        args_preview: dict[str, Any],
        data_version: str,
        idempotency_key: str,
    ) -> ApprovalRecord:
        """Persist checkpoint + pending approval + waiting status atomically."""
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            current = RunStatus(row["status"])
            if current != RunStatus.running:
                raise RunTransitionError(
                    f"只有 running 任务可以暂停等待审批，当前为 {current.value}"
                )
            cp_row = conn.execute(
                "SELECT version FROM checkpoints WHERE run_id=?", (run_id,)
            ).fetchone()
            version = (int(cp_row["version"]) + 1) if cp_row else 1
            conn.execute(
                "INSERT INTO checkpoints(run_id, state_json, version, upstream_version, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET state_json=excluded.state_json, "
                "version=excluded.version, upstream_version=excluded.upstream_version, "
                "updated_at=excluded.updated_at",
                (run_id, state_json, version, upstream_version, now, now),
            )
            conn.execute(
                "UPDATE runs SET status=?, updated_at=? WHERE run_id=? AND status=?",
                (
                    RunStatus.waiting_approval.value,
                    now,
                    run_id,
                    RunStatus.running.value,
                ),
            )
            conn.execute(
                "INSERT INTO approvals(approval_id, run_id, tool_call_id, tool_name, "
                "args_sha256, args_json, args_preview_json, data_version, idempotency_key, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    approval_id,
                    run_id,
                    tool_call_id,
                    tool_name,
                    args_sha256,
                    args_json,
                    json.dumps(args_preview, ensure_ascii=False, default=str),
                    data_version,
                    idempotency_key,
                    ApprovalStatus.pending.value,
                    now,
                ),
            )
            self._append_event_tx(
                conn,
                run_id,
                "checkpoint_saved",
                {
                    "version": version,
                    "state_bytes": len(state_json.encode("utf-8")),
                    "upstream_version": upstream_version,
                },
                ts=now,
            )
            self._append_event_tx(
                conn,
                run_id,
                "approval_requested",
                {
                    "approval_id": approval_id,
                    "tool_call_id": tool_call_id,
                    "tool": tool_name,
                    "arguments": args_preview,
                    "args_sha256": args_sha256,
                    "data_version": data_version,
                    "idempotency_key": idempotency_key,
                },
                ts=now,
            )
            approval_row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
        assert approval_row is not None
        return self._approval(approval_row)

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
        return self._approval(row) if row else None

    def get_pending_approval(self, run_id: str) -> ApprovalRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE run_id=? AND status=? "
                "ORDER BY created_at DESC LIMIT 1",
                (run_id, ApprovalStatus.pending.value),
            ).fetchone()
        return self._approval(row) if row else None

    def get_approval_for_call(
        self, run_id: str, tool_call_id: str
    ) -> ApprovalRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE run_id=? AND tool_call_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (run_id, tool_call_id),
            ).fetchone()
        return self._approval(row) if row else None

    def list_approvals(self, run_id: str) -> list[ApprovalRecord]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id=? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        return [self._approval(row) for row in rows]

    def claim_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        current_data_version: str | None,
        decided_by: str = "local_user",
    ) -> ApprovalClaim:
        """Atomically decide a pending approval. Only one concurrent caller wins."""
        if decision not in {"approve", "reject"}:
            raise ValueError("decision 必须是 approve 或 reject")
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT a.*, r.status AS run_status FROM approvals a "
                "JOIN runs r ON r.run_id=a.run_id WHERE a.approval_id=?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalConflictError("审批单不存在")
            if row["status"] != ApprovalStatus.pending.value:
                raise ApprovalConflictError(
                    f"审批单已处理：{row['status']}，不会重复执行"
                )
            if row["run_status"] != RunStatus.waiting_approval.value:
                raise ApprovalConflictError(
                    f"任务当前为 {row['run_status']}，不能处理该审批"
                )
            run_id = row["run_id"]
            if decision == "approve" and (
                current_data_version is not None
                and current_data_version != row["data_version"]
            ):
                conn.execute(
                    "UPDATE approvals SET status=?, decided_at=?, decided_by=? "
                    "WHERE approval_id=? AND status=?",
                    (
                        ApprovalStatus.stale.value,
                        now,
                        decided_by,
                        approval_id,
                        ApprovalStatus.pending.value,
                    ),
                )
                conn.execute(
                    "UPDATE runs SET status=?, updated_at=?, finished_at=?, "
                    "terminal_reason=? WHERE run_id=?",
                    (
                        RunStatus.needs_review.value,
                        now,
                        now,
                        "stale_approval",
                        run_id,
                    ),
                )
                self._append_event_tx(
                    conn,
                    run_id,
                    "approval_stale",
                    {
                        "approval_id": approval_id,
                        "approved_data_version": row["data_version"],
                        "current_data_version": current_data_version,
                    },
                    ts=now,
                )
                self._append_event_tx(
                    conn,
                    run_id,
                    "run_needs_review",
                    {"reason": "stale_approval"},
                    ts=now,
                )
                return ApprovalClaim(
                    outcome="stale",
                    approval_id=approval_id,
                    run_id=run_id,
                    run_status=RunStatus.needs_review,
                    message="数据版本已变化，旧审批失效；请重新发起导出",
                )

            if decision == "approve":
                conn.execute(
                    "UPDATE approvals SET status=?, decided_at=?, decided_by=? "
                    "WHERE approval_id=? AND status=?",
                    (
                        ApprovalStatus.approved.value,
                        now,
                        decided_by,
                        approval_id,
                        ApprovalStatus.pending.value,
                    ),
                )
                conn.execute(
                    "UPDATE runs SET status=?, updated_at=?, terminal_reason=NULL "
                    "WHERE run_id=? AND status=?",
                    (
                        RunStatus.queued.value,
                        now,
                        run_id,
                        RunStatus.waiting_approval.value,
                    ),
                )
                self._append_event_tx(
                    conn,
                    run_id,
                    "approval_approved",
                    {
                        "approval_id": approval_id,
                        "tool": row["tool_name"],
                        "tool_call_id": row["tool_call_id"],
                        "decided_by": decided_by,
                    },
                    ts=now,
                )
                self._append_event_tx(
                    conn,
                    run_id,
                    "run_queued",
                    {"reason": "approval_approved"},
                    ts=now,
                )
                return ApprovalClaim(
                    outcome="approved",
                    approval_id=approval_id,
                    run_id=run_id,
                    run_status=RunStatus.queued,
                    message="审批已通过，准备恢复执行",
                )

            conn.execute(
                "UPDATE approvals SET status=?, decided_at=?, decided_by=? "
                "WHERE approval_id=? AND status=?",
                (
                    ApprovalStatus.rejected.value,
                    now,
                    decided_by,
                    approval_id,
                    ApprovalStatus.pending.value,
                ),
            )
            conn.execute(
                "UPDATE runs SET status=?, updated_at=?, finished_at=?, "
                "terminal_reason=? WHERE run_id=? AND status=?",
                (
                    RunStatus.cancelled.value,
                    now,
                    now,
                    "approval_rejected",
                    run_id,
                    RunStatus.waiting_approval.value,
                ),
            )
            self._append_event_tx(
                conn,
                run_id,
                "approval_rejected",
                {
                    "approval_id": approval_id,
                    "tool": row["tool_name"],
                    "tool_call_id": row["tool_call_id"],
                    "decided_by": decided_by,
                },
                ts=now,
            )
            self._append_event_tx(
                conn,
                run_id,
                "run_cancelled",
                {"reason": "approval_rejected"},
                ts=now,
            )
            return ApprovalClaim(
                outcome="rejected",
                approval_id=approval_id,
                run_id=run_id,
                run_status=RunStatus.cancelled,
                message="已拒绝，未生成文件",
            )

    def cancel_waiting_or_queued(self, run_id: str, reason: str) -> bool:
        """Cancel a run that has no executor task; invalidates its pending approval."""
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                return False
            current = RunStatus(row["status"])
            if current not in {RunStatus.queued, RunStatus.waiting_approval}:
                return False
            if RunStatus.cancelled not in ALLOWED_TRANSITIONS[current]:
                return False
            pending = conn.execute(
                "SELECT approval_id FROM approvals WHERE run_id=? AND status=?",
                (run_id, ApprovalStatus.pending.value),
            ).fetchall()
            if pending:
                conn.execute(
                    "UPDATE approvals SET status=?, decided_at=?, decided_by=? "
                    "WHERE run_id=? AND status=?",
                    (
                        ApprovalStatus.cancelled.value,
                        now,
                        "local_user",
                        run_id,
                        ApprovalStatus.pending.value,
                    ),
                )
                self._append_event_tx(
                    conn,
                    run_id,
                    "approval_cancelled",
                    {"approval_ids": [r["approval_id"] for r in pending], "reason": reason},
                    ts=now,
                )
            conn.execute(
                "UPDATE runs SET status=?, updated_at=?, finished_at=?, terminal_reason=? "
                "WHERE run_id=? AND status=?",
                (RunStatus.cancelled.value, now, now, reason, run_id, current.value),
            )
            self._append_event_tx(
                conn, run_id, "run_cancelled", {"reason": reason}, ts=now
            )
        return True

    def events_after(
        self, run_id: str, after_seq: int = 0, limit: int = 1000
    ) -> list[EventRecord]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                (run_id, after_seq, limit),
            ).fetchall()
        return [self._event(row) for row in rows]

    def event_counts(self, run_id: str) -> dict[str, int]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT type, COUNT(*) AS n FROM events WHERE run_id=? GROUP BY type",
                (run_id,),
            ).fetchall()
        return {row["type"]: int(row["n"]) for row in rows}

    def get_artifact(self, idempotency_key: str) -> ArtifactRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return self._artifact(row) if row else None

    def list_artifacts(self, run_id: str) -> list[ArtifactRecord]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE run_id=? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        return [self._artifact(row) for row in rows]

    def begin_artifact(
        self,
        *,
        idempotency_key: str,
        run_id: str,
        tool_call_id: str,
        path: str,
        content_sha256: str,
        size_bytes: int,
    ) -> tuple[ArtifactRecord, bool]:
        """Return (record, newly_created).

        ``newly_created`` matters: a fresh "writing" intent is ready to write,
        while a pre-existing "writing" intent with no file is ambiguous and must
        be reviewed rather than retried.
        """
        now = now_iso()
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                return self._artifact(row), False
            conn.execute(
                "INSERT INTO artifacts(idempotency_key, run_id, tool_call_id, path, "
                "content_sha256, size_bytes, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    idempotency_key,
                    run_id,
                    tool_call_id,
                    path,
                    content_sha256,
                    size_bytes,
                    "writing",
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM artifacts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        assert row is not None
        return self._artifact(row), True

    def set_artifact_status(self, idempotency_key: str, status: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE artifacts SET status=?, updated_at=? WHERE idempotency_key=?",
                (status, now_iso(), idempotency_key),
            )

    def recover_interrupted_runs(self) -> int:
        """Called once on process start. Never claims instruction-level crash recovery."""
        now = now_iso()
        count = 0
        with self._write() as conn:
            rows = conn.execute(
                "SELECT run_id, status FROM runs WHERE status IN (?, ?)",
                (RunStatus.queued.value, RunStatus.running.value),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE runs SET status=?, updated_at=?, finished_at=?, terminal_reason=? "
                    "WHERE run_id=? AND status IN (?, ?)",
                    (
                        RunStatus.needs_review.value,
                        now,
                        now,
                        "process_interrupted",
                        row["run_id"],
                        RunStatus.queued.value,
                        RunStatus.running.value,
                    ),
                )
                self._append_event_tx(
                    conn,
                    row["run_id"],
                    "run_needs_review",
                    {"reason": "process_interrupted", "previous_status": row["status"]},
                    ts=now,
                )
                count += 1
        return count
