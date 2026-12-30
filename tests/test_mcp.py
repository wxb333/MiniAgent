from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import time

from miniagent_app.assistant import SalesAssistant
from miniagent_app.mcp_client import MCPMetricsClient, _safe_child_env, build_project_mcp_client
from miniagent_runtime import MCPUnavailableError
from conftest import ROOT, make_config, requires_subprocess


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@requires_subprocess
async def test_real_stdio_server_discovery_call_and_version():
    client = build_project_mcp_client()
    tools = await client.discover(timeout=10)
    names = {tool["name"] for tool in tools}
    assert {"get_metric_definition", "get_data_version"} <= names
    definition = await client.call_tool(
        "get_metric_definition", {"metric": "net_sales"}, timeout=10
    )
    assert definition["kind"] == "metric_definitions"
    assert definition["metrics"]["net_sales"]["label"] == "净销售额"
    assert "已支付金额减去退款金额" in definition["metrics"]["net_sales"]["definition"]
    version = await client.call_tool("get_data_version", {}, timeout=10)
    assert version["data_version"].startswith("sales-v1-")


@requires_subprocess
async def test_unavailable_server_returns_explicit_error_and_does_not_hang():
    client = MCPMetricsClient(
        command=sys.executable,
        args=["-c", "import sys; sys.exit(7)"],
        cwd=ROOT,
        env=_safe_child_env(ROOT, ROOT / "data"),
        default_timeout=2,
    )
    started = time.perf_counter()
    try:
        await client.discover(timeout=2)
    except MCPUnavailableError as exc:
        assert "不可用" in str(exc) or "discover" in str(exc)
    else:
        raise AssertionError("server exit should be reported as MCPUnavailableError")
    assert time.perf_counter() - started < 5


@requires_subprocess
async def test_real_call_timeout_terminates_child_process(tmp_path):
    pid_file = tmp_path / "slow-mcp.pid"
    env = _safe_child_env(ROOT, ROOT / "data")
    env["MINIAGENT_SLOW_PID_FILE"] = str(pid_file)
    client = MCPMetricsClient(
        command=sys.executable,
        args=[str(ROOT / "tests" / "mcp_slow_server.py")],
        cwd=ROOT,
        env=env,
        default_timeout=0.6,
    )
    try:
        await client.call_tool("slow_echo", {"delay": 5.0, "value": "late"}, timeout=0.5)
    except MCPUnavailableError as exc:
        assert "超时" in str(exc)
    else:
        raise AssertionError("slow MCP call should time out")
    assert pid_file.is_file()
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and _pid_alive(pid):
        await asyncio.sleep(0.1)
    assert not _pid_alive(pid), f"MCP child process {pid} was left alive after timeout"


@requires_subprocess
async def test_assistant_probe_and_offline_agent_can_call_mcp_definition_tool(tmp_path):
    config = make_config(tmp_path, mcp_enabled=True)
    assistant = SalesAssistant(config)
    try:
        status = await assistant.probe_mcp()
        assert status["available"] is True
        assert "get_metric_definition" in status["tools"]
        record = await assistant.runtime.run_now("净销售额的口径是什么", mode="offline")
        assert record.status.value == "succeeded", record
        assert record.final_answer and "净销售额" in record.final_answer
        assert "已支付金额减去退款金额" in record.final_answer
        events = assistant.store.events_after(record.run_id)
        tool_events = [
            e for e in events if e.type == "tool_finished" and e.payload.get("tool") == "get_metric_definition"
        ]
        assert len(tool_events) == 1 and tool_events[0].payload["ok"] is True
        assert tool_events[0].payload["data"]["metrics"]["net_sales"]["label"] == "净销售额"
    finally:
        await assistant.shutdown()
