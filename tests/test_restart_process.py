from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from miniagent_runtime import RunStatus, Store
from conftest import ROOT, make_config, requires_subprocess


def _parse_result(stdout: str) -> dict:
    lines = [line for line in stdout.splitlines() if line.startswith("RESULT_JSON=")]
    assert lines, f"worker printed no RESULT_JSON; stdout tail={stdout[-1500:]!r}"
    return json.loads(lines[-1][len("RESULT_JSON=") :])


def _env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["MINIAGENT_HOME"] = str(tmp_path / "restart-var")
    env["MINIAGENT_MCP_ENABLED"] = "0"
    env["MINIAGENT_MODEL_MODE"] = "offline"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return env


def _run_worker(args: list[str], env: dict[str, str]) -> dict:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "restart_worker.py"), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"worker {args[0]} failed (exit {completed.returncode})\n"
            f"stdout={completed.stdout[-3000:]}\nstderr={completed.stderr[-3000:]}"
        )
    return _parse_result(completed.stdout)


@requires_subprocess
def test_actual_process_a_suspends_then_process_b_approves_and_exports_once(tmp_path):
    """Real OS restart: process A exits; process B is a fresh interpreter."""
    env = _env(tmp_path)
    prepared = _run_worker(["prepare"], env)
    assert prepared["status"] == "waiting_approval"
    assert prepared["args_preview"] == {
        "format": "csv",
        "metric": "net_sales",
        "region": "华东",
    }
    assert prepared["region_finished_before"] == 1
    assert prepared["export_started_before"] == 0
    assert prepared["artifact_count_before"] == 0
    assert prepared["report_files_before"] == []
    db_path = tmp_path / "restart-var" / "miniagent.sqlite3"
    store = Store(db_path)
    try:
        waiting = store.get_run(prepared["run_id"])
        assert waiting.status == RunStatus.waiting_approval
        checkpoint = store.load_checkpoint(prepared["run_id"])
        assert checkpoint and checkpoint["version"] == prepared["checkpoint_version"]
        assert store.get_approval(prepared["approval_id"]).status.value == "pending"
    finally:
        store.close()

    # This call launches a brand-new Python process. It has no model/tool objects
    # from process A; it loads the checkpoint and SQLite session from disk.
    approved = _run_worker(["approve", "--approval-id", prepared["approval_id"]], env)
    assert approved["pid"] != prepared["pid"]
    assert approved["status"] == "succeeded"
    assert approved["artifact_count"] == 1
    assert approved["artifact_statuses"] == ["written"]
    assert len(approved["report_files_after"]) == 1
    assert approved["approval_status"] == "approved"
    assert approved["region_finished_after"] == prepared["region_finished_before"] == 1
    assert approved["export_started_after"] == 1
    assert approved["model_started_after"] == prepared["model_started_before"] + 1
    assert "CSV 报告已生成" in approved["final_answer"]

    # The database and filesystem still agree after both worker processes exited.
    store = Store(db_path)
    try:
        final = store.get_run(prepared["run_id"])
        assert final.status == RunStatus.succeeded
        assert final.terminal_reason is None
        artifacts = store.list_artifacts(prepared["run_id"])
        assert len(artifacts) == 1 and artifacts[0].status == "written"
        files = list((tmp_path / "restart-var" / "artifacts" / "reports").glob("*.csv"))
        assert len(files) == 1 and files[0].name == Path(artifacts[0].path).name
    finally:
        store.close()
