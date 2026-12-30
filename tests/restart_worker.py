"""OS-process worker for the real cross-process approval recovery acceptance test."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from miniagent_app.assistant import AppConfig, SalesAssistant


ROOT = Path(__file__).resolve().parent.parent


def _config() -> AppConfig:
    # MINIAGENT_HOME and MINIAGENT_MCP_ENABLED are set by the parent test.
    config = AppConfig.from_env(project_root=ROOT)
    if config.var_dir == ROOT / "var":
        raise RuntimeError("restart worker refused to use default var directory")
    return config


def _count(assistant: SalesAssistant, run_id: str, *, event_type: str, tool_name: str | None = None) -> int:
    return sum(
        1
        for event in assistant.store.events_after(run_id)
        if event.type == event_type
        and (tool_name is None or event.payload.get("tool") == tool_name)
    )


async def prepare() -> None:
    assistant = SalesAssistant(_config())
    try:
        assistant.runtime.recover_interrupted_runs()
        first = await assistant.runtime.run_now("按地区统计已支付金额", mode="offline")
        second = await assistant.runtime.run_now(
            "扣掉退款，再按净额排名", session_id=first.session_id, mode="offline"
        )
        waiting = await assistant.runtime.run_now(
            "只看华东并导出报告", session_id=first.session_id, mode="offline"
        )
        assert first.status.value == "succeeded" and second.status.value == "succeeded"
        assert waiting.status.value == "waiting_approval"
        approval = assistant.store.get_pending_approval(waiting.run_id)
        checkpoint = assistant.store.load_checkpoint(waiting.run_id)
        assert approval is not None and checkpoint is not None
        data = {
            "session_id": first.session_id,
            "run_id": waiting.run_id,
            "approval_id": approval.approval_id,
            "status": waiting.status.value,
            "args_preview": approval.args_preview,
            "checkpoint_version": checkpoint["version"],
            "region_finished_before": _count(
                assistant, waiting.run_id, event_type="tool_finished", tool_name="region_summary"
            ),
            "export_started_before": _count(
                assistant, waiting.run_id, event_type="tool_started", tool_name="export_report"
            ),
            "model_started_before": _count(assistant, waiting.run_id, event_type="model_started"),
            "artifact_count_before": len(assistant.store.list_artifacts(waiting.run_id)),
            "report_files_before": [p.name for p in (assistant.config.artifact_dir / "reports").glob("*.csv")]
            if (assistant.config.artifact_dir / "reports").exists()
            else [],
            "pid": os.getpid(),
        }
        print("RESULT_JSON=" + json.dumps(data, ensure_ascii=False), flush=True)
    finally:
        await assistant.shutdown()


async def approve(approval_id: str) -> None:
    assistant = SalesAssistant(_config())
    try:
        assistant.runtime.recover_interrupted_runs()
        claim = await assistant.runtime.decide_approval(
            approval_id, "approve", decided_by="restart_test_process_b"
        )
        assert claim.outcome == "approved", claim
        final = await assistant.runtime.wait_for_run(claim.run_id, timeout=30)
        artifacts = assistant.store.list_artifacts(claim.run_id)
        reports = sorted(p.name for p in (assistant.config.artifact_dir / "reports").glob("*.csv"))
        data = {
            "pid": os.getpid(),
            "status": final.status.value,
            "terminal_reason": final.terminal_reason,
            "final_answer": final.final_answer,
            "artifact_count": len(artifacts),
            "artifact_statuses": [a.status for a in artifacts],
            "report_files_after": reports,
            "region_finished_after": _count(
                assistant, claim.run_id, event_type="tool_finished", tool_name="region_summary"
            ),
            "export_started_after": _count(
                assistant, claim.run_id, event_type="tool_started", tool_name="export_report"
            ),
            "model_started_after": _count(assistant, claim.run_id, event_type="model_started"),
            "approval_status": assistant.store.get_approval(approval_id).status.value,
        }
        print("RESULT_JSON=" + json.dumps(data, ensure_ascii=False), flush=True)
    finally:
        await assistant.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "approve"])
    parser.add_argument("--approval-id", default="")
    args = parser.parse_args()
    if args.action == "prepare":
        asyncio.run(prepare())
    else:
        asyncio.run(approve(args.approval_id))


if __name__ == "__main__":
    main()
