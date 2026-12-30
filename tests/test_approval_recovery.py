from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from miniagent_app.assistant import SalesAssistant
from miniagent_app.sales_tools import ExportReportArgs
from miniagent_runtime import (
    ApprovalConflictError,
    RunStatus,
    Store,
    ToolCallContext,
)
from conftest import make_config


async def _reach_pending_export(assistant: SalesAssistant) -> tuple[str, str]:
    graph = assistant.runtime
    first = await graph.run_now("按地区统计已支付金额", mode="offline")
    assert first.status == RunStatus.succeeded
    second = await graph.run_now(
        "扣掉退款，再按净额排名", session_id=first.session_id, mode="offline"
    )
    assert second.status == RunStatus.succeeded
    waiting = await graph.run_now(
        "只看华东并导出报告", session_id=first.session_id, mode="offline"
    )
    assert waiting.status == RunStatus.waiting_approval, waiting
    approval = assistant.store.get_pending_approval(waiting.run_id)
    assert approval is not None
    return waiting.run_id, approval.approval_id


def _event_counts(store: Store, run_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in store.events_after(run_id):
        counts[event.type] = counts.get(event.type, 0) + 1
    return counts


def _export_started(store: Store, run_id: str) -> int:
    return sum(
        1
        for event in store.events_after(run_id)
        if event.type == "tool_started" and event.payload.get("tool") == "export_report"
    )


def _region_finished(store: Store, run_id: str) -> int:
    return sum(
        1
        for event in store.events_after(run_id)
        if event.type == "tool_finished" and event.payload.get("tool") == "region_summary"
    )


def _csv_files(assistant: SalesAssistant) -> list[Path]:
    root = assistant.config.artifact_dir / "reports"
    return sorted(root.glob("*.csv")) if root.exists() else []


async def test_shutdown_reopen_and_approve_resumes_checkpoint_without_reanalysis(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    before_analysis = _region_finished(assistant.store, run_id)
    assert before_analysis == 1
    assert _export_started(assistant.store, run_id) == 0
    approval = assistant.store.get_pending_approval(run_id)
    assert approval is not None
    assert approval.tool_name == "export_report"
    assert approval.args_preview["region"] == "华东"
    assert approval.args_preview["metric"] == "net_sales"
    assert approval.args_preview["format"] == "csv"
    checkpoint = assistant.store.load_checkpoint(run_id)
    assert checkpoint is not None and checkpoint["version"] >= 1
    assert checkpoint["upstream_version"] == "openai-agents:0.30.0"

    await assistant.shutdown()
    # A new object has no in-memory run tasks or model state; only SQLite carries state.
    reopened = SalesAssistant(cfg)
    try:
        reopened.runtime.recover_interrupted_runs()
        assert reopened.store.get_run(run_id).status == RunStatus.waiting_approval
        claim = await reopened.runtime.decide_approval(approval_id, "approve")
        assert claim.outcome == "approved" and claim.run_status == RunStatus.queued
        final = await reopened.runtime.wait_for_run(run_id, timeout=15)
        assert final.status == RunStatus.succeeded, final
        assert final.terminal_reason is None
        assert final.final_answer and "CSV 报告已生成" in final.final_answer
        # The earlier region summary and the pre-approval model turns were not replayed.
        assert _region_finished(reopened.store, run_id) == before_analysis
        assert _export_started(reopened.store, run_id) == 1
        artifacts = reopened.store.list_artifacts(run_id)
        assert len(artifacts) == 1 and artifacts[0].status == "written"
        files = _csv_files(reopened)
        assert len(files) == 1 and files[0].is_file()
        assert files[0].name == Path(artifacts[0].path).name
        assert files[0].stat().st_size == artifacts[0].size_bytes
        with pytest.raises(ApprovalConflictError):
            await reopened.runtime.decide_approval(approval_id, "approve")
        assert len(_csv_files(reopened)) == 1
        assert reopened.store.get_approval(approval_id).status.value == "approved"
    finally:
        await reopened.shutdown()


async def test_two_concurrent_approvals_only_one_wins_and_one_artifact_is_written(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    try:
        results = await asyncio.gather(
            assistant.runtime.decide_approval(approval_id, "approve"),
            assistant.runtime.decide_approval(approval_id, "approve"),
            return_exceptions=True,
        )
        wins = [item for item in results if getattr(item, "outcome", None) == "approved"]
        conflicts = [item for item in results if isinstance(item, ApprovalConflictError)]
        assert len(wins) == 1, results
        assert len(conflicts) == 1, results
        final = await assistant.runtime.wait_for_run(run_id, timeout=15)
        assert final.status == RunStatus.succeeded
        assert len(assistant.store.list_artifacts(run_id)) == 1
        assert len(_csv_files(assistant)) == 1
        assert _export_started(assistant.store, run_id) == 1
        assert assistant.store.get_run(run_id).status == RunStatus.succeeded
    finally:
        await assistant.shutdown()


def test_cross_connection_atomic_approval_claim_accepts_exactly_one_transaction(tmp_path):
    """Two independent SQLite connections hit BEGIN IMMEDIATE at the same time."""
    cfg = make_config(tmp_path)
    # Reuse a running event loop in this sync test only for setup/teardown.
    assistant = SalesAssistant(cfg)
    run_id, approval_id = asyncio.run(_reach_pending_export(assistant))
    asyncio.run(assistant.shutdown())
    current_version = None
    probe_store = Store(cfg.db_path)
    try:
        current_version = assistant.analytics.data_version
        approval = probe_store.get_approval(approval_id)
        assert approval is not None
        barrier = threading.Barrier(2)
        stores = [Store(cfg.db_path), Store(cfg.db_path)]

        def worker(store: Store):
            barrier.wait(timeout=5)
            try:
                return store.claim_approval(
                    approval_id, "approve", current_data_version=current_version
                ).outcome
            except ApprovalConflictError:
                return "conflict"
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(worker, stores))
        assert sorted(outcomes) == ["approved", "conflict"], outcomes
        approvals = probe_store.list_approvals(run_id)
        assert len(approvals) == 1 and approvals[0].status.value == "approved"
        assert probe_store.get_run(run_id).status == RunStatus.queued
        # The direct claim only changes state. No duplicate executor or file appears yet.
        assert len(_csv_files(assistant)) == 0
    finally:
        probe_store.close()


async def test_rejection_creates_no_file_and_leaves_run_cancelled(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    try:
        claim = await assistant.runtime.decide_approval(approval_id, "reject")
        assert claim.outcome == "rejected" and claim.run_status == RunStatus.cancelled
        final = await assistant.runtime.wait_for_run(run_id, timeout=5)
        assert final.status == RunStatus.cancelled
        assert final.terminal_reason == "approval_rejected"
        assert final.final_answer is None
        assert assistant.store.list_artifacts(run_id) == []
        assert _csv_files(assistant) == []
        assert _export_started(assistant.store, run_id) == 0
        assert assistant.store.get_approval(approval_id).status.value == "rejected"
        assert not any(
            e.type == "tool_finished" and e.payload.get("tool") == "export_report"
            for e in assistant.store.events_after(run_id)
        )
    finally:
        await assistant.shutdown()


async def test_changed_data_version_invalidates_old_approval_without_writing(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    old_version = assistant.analytics.data_version
    try:
        # Simulate the source data changing after the approval card was shown.
        assistant.runtime.data_version_getter = lambda: "sales-v1-changed-after-approval"
        claim = await assistant.runtime.decide_approval(approval_id, "approve")
        assert claim.outcome == "stale"
        assert claim.run_status == RunStatus.needs_review
        final = await assistant.runtime.wait_for_run(run_id, timeout=5)
        assert final.status == RunStatus.needs_review
        assert final.terminal_reason == "stale_approval"
        assert final.final_answer is None
        assert _csv_files(assistant) == []
        assert _export_started(assistant.store, run_id) == 0
        approval = assistant.store.get_approval(approval_id)
        assert approval.status.value == "stale"
        assert approval.data_version == old_version
        types = [e.type for e in assistant.store.events_after(run_id)]
        assert "approval_stale" in types and "run_needs_review" in types
    finally:
        await assistant.shutdown()


async def test_uncertain_write_intent_pauses_needs_review_and_never_auto_retries(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    try:
        approval = assistant.store.get_approval(approval_id)
        assert approval is not None
        content, meta = assistant.analytics.export_report(metric="net_sales", region="华东")
        target_relative = f"reports/report-{approval.idempotency_key}.csv"
        # Crash window: intent committed, but process died before the file existed.
        assistant.store.begin_artifact(
            idempotency_key=approval.idempotency_key,
            run_id=run_id,
            tool_call_id=approval.tool_call_id,
            path=target_relative,
            content_sha256=meta["content_sha256"],
            size_bytes=len(content),
        )
        target = cfg.artifact_dir / target_relative
        assert not target.exists()
        claim = await assistant.runtime.decide_approval(approval_id, "approve")
        assert claim.outcome == "approved"
        final = await assistant.runtime.wait_for_run(run_id, timeout=15)
        assert final.status == RunStatus.needs_review
        assert final.terminal_reason == "uncertain_write"
        assert final.final_answer is None
        assert not target.exists()
        assert len(_csv_files(assistant)) == 0
        artifacts = assistant.store.list_artifacts(run_id)
        assert len(artifacts) == 1 and artifacts[0].status == "uncertain"
        assert _export_started(assistant.store, run_id) == 1
        assert not any(
            e.type == "tool_retry_scheduled" and e.payload.get("tool") == "export_report"
            for e in assistant.store.events_after(run_id)
        )
        with pytest.raises(ApprovalConflictError):
            await assistant.runtime.decide_approval(approval_id, "approve")
        assert not target.exists()
    finally:
        await assistant.shutdown()


async def test_existing_file_is_adopted_only_after_hash_verification(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    try:
        approval = assistant.store.get_approval(approval_id)
        assert approval is not None
        content, meta = assistant.analytics.export_report(metric="net_sales", region="华东")
        target_relative = f"reports/report-{approval.idempotency_key}.csv"
        target = cfg.artifact_dir / target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        # Crash window in the other direction: atomic replace succeeded but the
        # process died before the DB status was updated. The bytes are verifiable.
        assistant.store.begin_artifact(
            idempotency_key=approval.idempotency_key,
            run_id=run_id,
            tool_call_id=approval.tool_call_id,
            path=target_relative,
            content_sha256=meta["content_sha256"],
            size_bytes=len(content),
        )
        await assistant.runtime.decide_approval(approval_id, "approve")
        final = await assistant.runtime.wait_for_run(run_id, timeout=15)
        assert final.status == RunStatus.succeeded
        artifacts = assistant.store.list_artifacts(run_id)
        assert len(artifacts) == 1 and artifacts[0].status == "written"
        assert len(_csv_files(assistant)) == 1
        export_events = [
            e
            for e in assistant.store.events_after(run_id)
            if e.type == "tool_finished" and e.payload.get("tool") == "export_report"
        ]
        assert len(export_events) == 1 and export_events[0].payload["ok"] is True
        assert export_events[0].payload["data"]["reused"] is True
    finally:
        await assistant.shutdown()


async def test_duplicate_export_key_reuses_bytes_instead_of_rewriting(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    run_id, approval_id = await _reach_pending_export(assistant)
    try:
        await assistant.runtime.decide_approval(approval_id, "approve")
        final = await assistant.runtime.wait_for_run(run_id, timeout=15)
        assert final.status == RunStatus.succeeded
        files_before = _csv_files(assistant)
        assert len(files_before) == 1
        artifact = assistant.store.list_artifacts(run_id)[0]
        original_stat = files_before[0].stat()
        # Re-invoking the domain handler with the same trusted idempotency key
        # must return the same artifact, with no second file and no rewrite.
        approval = assistant.store.get_approval(approval_id)
        assert approval is not None
        result = await assistant.toolset.export_report(
            ExportReportArgs(metric="net_sales", region="华东", format="csv"),
            ToolCallContext(
                run_id=run_id,
                tool_call_id=approval.tool_call_id,
                idempotency_key=approval.idempotency_key,
            ),
        )
        assert result["reused"] is True
        assert result["path"] == artifact.path
        assert result["content_sha256"] == artifact.content_sha256
        assert len(_csv_files(assistant)) == 1
        assert files_before[0].stat().st_mtime_ns == original_stat.st_mtime_ns
        assert len(assistant.store.list_artifacts(run_id)) == 1
    finally:
        await assistant.shutdown()
