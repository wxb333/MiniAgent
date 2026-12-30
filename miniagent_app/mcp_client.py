"""Controlled MCP stdio client: fixed command, timeout, explicit cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from miniagent_runtime.errors import MCPUnavailableError


def _safe_child_env(project_root: Path, data_dir: Path) -> dict[str, str]:
    """Do not inherit API keys or other secrets by default."""
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["MINIAGENT_DATA_DIR"] = str(data_dir)
    # The child is launched with cwd=project_root. PYTHONPATH makes `-m`
    # deterministic even if the service is started from another directory.
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(project_root) + (os.pathsep + existing if existing else "")
    return env


class MCPMetricsClient:
    """Starts a fresh local stdio process per operation and always tears it down."""

    def __init__(
        self,
        *,
        command: str,
        args: list[str],
        cwd: str | Path,
        env: dict[str, str] | None = None,
        default_timeout: float = 5.0,
    ) -> None:
        self.command = command
        self.args = list(args)
        self.cwd = str(cwd)
        self.env = env
        self.default_timeout = default_timeout

    def _params(self) -> StdioServerParameters:
        return StdioServerParameters(
            command=self.command,
            args=self.args,
            cwd=self.cwd,
            env=self.env,
            encoding="utf-8",
            encoding_error_handler="replace",
        )

    async def _run(
        self,
        operation: Callable[[ClientSession], Awaitable[Any]],
        *,
        timeout: float | None = None,
        operation_name: str,
    ) -> Any:
        budget = self.default_timeout if timeout is None else timeout
        if budget <= 0:
            raise ValueError("MCP timeout 必须 > 0")

        async def inner() -> Any:
            async with stdio_client(self._params()) as (read_stream, write_stream):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=budget,
                ) as session:
                    await session.initialize()
                    return await operation(session)

        try:
            return await asyncio.wait_for(inner(), timeout=budget)
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise MCPUnavailableError(
                f"本地 MCP 服务 {operation_name} 超时（{budget:g}s），子进程已清理"
            ) from exc
        except MCPUnavailableError:
            raise
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            # ExceptionGroup from an anyio task group is flattened to a short,
            # non-secret diagnostic. Nothing from the local environment is logged.
            detail = str(exc)
            if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
                detail = "; ".join(type(e).__name__ + ":" + str(e) for e in exc.exceptions[:2])
            raise MCPUnavailableError(
                f"本地 MCP 服务不可用（{operation_name}）：{type(exc).__name__}: {detail[:240]}"
            ) from exc

    async def discover(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        async def operation(session: ClientSession) -> list[dict[str, Any]]:
            result = await session.list_tools()
            tools: list[dict[str, Any]] = []
            for tool in result.tools:
                tools.append(
                    {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": getattr(tool, "input_schema", None) or {},
                    }
                )
            return tools

        return await self._run(operation, timeout=timeout, operation_name="discover")

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        async def operation(session: ClientSession) -> dict[str, Any]:
            result = await session.call_tool(name, arguments or {})
            if getattr(result, "is_error", False):
                text = _text_content(result)
                raise MCPUnavailableError(f"MCP 工具 {name} 返回错误：{text[:300]}")
            structured = getattr(result, "structured_content", None)
            if isinstance(structured, dict):
                # Some MCPServer versions wrap a returned dict under "result".
                if set(structured) == {"result"} and isinstance(structured["result"], dict):
                    return structured["result"]
                return structured
            text = _text_content(result)
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except json.JSONDecodeError:
                return {"text": text}

        return await self._run(
            operation, timeout=timeout, operation_name=f"call {name}"
        )


def _text_content(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def build_project_mcp_client(
    *, project_dir: str | Path | None = None, data_dir: str | Path | None = None
) -> MCPMetricsClient:
    root = Path(project_dir).resolve() if project_dir else project_root()
    data = Path(data_dir).resolve() if data_dir else root / "data"
    return MCPMetricsClient(
        command=sys.executable,
        args=["-m", "miniagent_app.mcp_server"],
        cwd=root,
        env=_safe_child_env(root, data),
        default_timeout=5.0,
    )
