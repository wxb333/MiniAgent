from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import anyio
import pytest

from miniagent_app.assistant import AppConfig, SalesAssistant


ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

_CAN_SPAWN: bool | None = None


def can_spawn_piped_process() -> bool:
    """Check whether the test environment supports subprocess pipes."""
    global _CAN_SPAWN
    if _CAN_SPAWN is None:
        async def probe() -> bool:
            try:
                process = await anyio.open_process(
                    [sys.executable, "-c", "print('ok')"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except (PermissionError, OSError):
                return False
            try:
                await process.wait()
                return True
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()

        try:
            _CAN_SPAWN = asyncio.run(probe())
        except Exception:
            _CAN_SPAWN = False
    return _CAN_SPAWN


requires_subprocess = pytest.mark.skipif(
    not can_spawn_piped_process(),
    reason="当前环境无法创建带管道的子进程，跳过依赖进程通信的测试",
)


def make_config(tmp_path: Path, **overrides) -> AppConfig:
    defaults = dict(
        project_root=ROOT,
        data_dir=DATA_DIR,
        var_dir=tmp_path / "var",
        default_mode="offline",
        max_turns=10,
        total_timeout_seconds=20.0,
        duplicate_threshold=2,
        max_parallel=2,
        context_char_budget=18000,
        openai_api_key=None,
        openai_base_url=None,
        openai_model=None,
        mcp_enabled=False,
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    return make_config(tmp_path)
