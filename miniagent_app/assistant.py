"""Dependency wiring for the sales application; keeps business policy out of the runtime."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents import OpenAIChatCompletionsModel
from openai import AsyncOpenAI

from miniagent_runtime import (
    AgentRuntime,
    RuntimeSettings,
    Store,
    ToolRegistry,
)
from miniagent_runtime.errors import ModelConfigurationError

from .analytics import SalesAnalytics, compute_data_version
from .mcp_client import MCPMetricsClient, build_project_mcp_client
from .offline_model import build_offline_model
from .sales_tools import SalesToolset


SALES_INSTRUCTIONS = """你是 MiniAgent 的本地销售数据分析助手。只根据已注册工具返回的真实结果回答。
规则：
1. 指标口径不明时先澄清，不得自行假设；不确定表结构时先调用 get_data_schema。
2. 金额内部用整数分计算、结果用元展示；不要写任意 SQL、生成代码或访问任意文件。
3. 需要同时比较多个地区等独立只读汇总时，优先调用 analyze_batch（只读且可并发的工具）；不要把导出或相互依赖步骤放进批次。
4. export_report 是写操作，调用后系统会暂停等待人工审批；审批前不得声称已导出。被拒绝时不得生成文件。
5. 工具失败时明确说明缺失项，不能把未完成说成成功。最终答复用简洁中文，并带数据版本（若结果提供）。
6. 只使用工具观察中的数字、排名、图表和文件信息，不编造数据或引用不存在的产物。"""


def _load_dotenv(path: Path) -> None:
    """Tiny optional .env loader; existing process env always wins."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _env_optional_int(name: str) -> int | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        return None


@dataclass
class AppConfig:
    project_root: Path
    data_dir: Path
    var_dir: Path
    default_mode: str = "offline"
    max_turns: int = 10
    total_timeout_seconds: float = 60.0
    duplicate_threshold: int = 2
    max_parallel: int = 2
    context_char_budget: int = 18000
    max_output_tokens: int | None = None
    openai_api_key: str | None = field(default=None, repr=False)
    openai_base_url: str | None = None
    openai_model: str | None = None
    real_timeout_seconds: float = 30.0
    real_verified: bool = False
    mcp_enabled: bool = True
    mcp_timeout_seconds: float = 5.0

    @property
    def db_path(self) -> Path:
        return self.var_dir / "miniagent.sqlite3"

    @property
    def artifact_dir(self) -> Path:
        return self.var_dir / "artifacts"

    @property
    def real_configured(self) -> bool:
        return bool(self.openai_api_key and self.openai_model)

    @classmethod
    def from_env(
        cls, *, project_root: str | Path | None = None, var_dir: str | Path | None = None
    ) -> "AppConfig":
        root = Path(project_root).resolve() if project_root else Path(__file__).resolve().parent.parent
        _load_dotenv(root / ".env")
        data_value = os.environ.get("MINIAGENT_DATA_DIR")
        data_dir = (
            (root / data_value).resolve() if data_value and not Path(data_value).is_absolute()
            else Path(data_value).resolve() if data_value else root / "data"
        )
        if var_dir is not None:
            home = Path(var_dir).resolve()
        else:
            home_value = os.environ.get("MINIAGENT_HOME", "var")
            home = (
                (root / home_value).resolve()
                if not Path(home_value).is_absolute()
                else Path(home_value).resolve()
            )
        mode = os.environ.get("MINIAGENT_MODEL_MODE", "offline").strip().lower() or "offline"
        return cls(
            project_root=root,
            data_dir=data_dir,
            var_dir=home,
            default_mode=mode if mode in {"offline", "real"} else "offline",
            max_turns=_env_int("MINIAGENT_MAX_TURNS", 10),
            total_timeout_seconds=_env_float("MINIAGENT_TOTAL_TIMEOUT_SECONDS", 60.0),
            duplicate_threshold=_env_int("MINIAGENT_DUPLICATE_THRESHOLD", 2),
            max_parallel=_env_int("MINIAGENT_MAX_PARALLEL", 2),
            context_char_budget=_env_int("MINIAGENT_CONTEXT_CHAR_BUDGET", 18000),
            max_output_tokens=_env_optional_int("MINIAGENT_MAX_OUTPUT_TOKENS"),
            openai_api_key=os.environ.get("OPENAI_API_KEY") or None,
            openai_base_url=os.environ.get("OPENAI_BASE_URL") or None,
            openai_model=os.environ.get("OPENAI_MODEL") or None,
            real_timeout_seconds=_env_float("MINIAGENT_REAL_TIMEOUT_SECONDS", 30.0),
            real_verified=os.environ.get("MINIAGENT_REAL_VERIFIED", "0").lower()
            in {"1", "true", "yes"},
            mcp_enabled=os.environ.get("MINIAGENT_MCP_ENABLED", "1").lower()
            not in {"0", "false", "no", "off"},
            mcp_timeout_seconds=_env_float("MINIAGENT_MCP_TIMEOUT_SECONDS", 5.0),
        )


class SalesAssistant:
    """An application instance that can serve CLI, tests, and FastAPI on one SQLite file."""

    def __init__(
        self,
        config: AppConfig,
        *,
        mcp_client: MCPMetricsClient | None = None,
    ) -> None:
        self.config = config
        if self.config.default_mode == "real" and not self.config.real_configured:
            self.config.default_mode = "offline"
        self.config.var_dir.mkdir(parents=True, exist_ok=True)
        self.config.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.analytics = SalesAnalytics(self.config.data_dir)
        self.store = Store(self.config.db_path)
        self.registry = ToolRegistry()
        self.mcp_client = (
            mcp_client
            if mcp_client is not None
            else build_project_mcp_client(
                project_dir=self.config.project_root, data_dir=self.config.data_dir
            )
            if self.config.mcp_enabled
            else None
        )
        self.mcp_status: dict[str, Any] = {
            "available": False,
            "checked": False,
            "tools": [],
            "error": None if self.mcp_client is not None else "MCP 已禁用",
        }

        async def metric_provider(metric: str | None) -> dict[str, Any]:
            if self.mcp_client is None:
                return self.analytics.metric_definitions(metric)
            arguments = {"metric": metric} if metric is not None else {}
            return await self.mcp_client.call_tool(
                "get_metric_definition", arguments, timeout=self.config.mcp_timeout_seconds
            )

        self.toolset = SalesToolset(
            self.analytics,
            store=self.store,
            artifact_dir=self.config.artifact_dir,
            metric_definition_provider=metric_provider,
        )
        self.toolset.register(self.registry)
        self._real_model: OpenAIChatCompletionsModel | None = None
        self.runtime = AgentRuntime(
            store=self.store,
            registry=self.registry,
            model_factory=self._model_factory,
            instructions=SALES_INSTRUCTIONS,
            settings=RuntimeSettings(
                max_turns=self.config.max_turns,
                total_timeout_seconds=self.config.total_timeout_seconds,
                duplicate_threshold=self.config.duplicate_threshold,
                max_parallel=self.config.max_parallel,
                context_char_budget=self.config.context_char_budget,
                max_output_tokens=self.config.max_output_tokens,
            ),
            data_version_getter=lambda: compute_data_version(self.config.data_dir),
            authorizer=self._authorize,
        )

    def _authorize(self, spec: Any, args: Any) -> bool:
        """Application-level allowlist. The registry itself is trusted configuration."""
        return spec.name in self.registry

    def _model_factory(self, mode: str, run_id: str) -> Any:
        if mode == "offline":
            return build_offline_model()
        if not self.config.real_configured:
            raise ModelConfigurationError(
                "真实模型未配置：请同时设置 OPENAI_API_KEY 与 OPENAI_MODEL（可选 OPENAI_BASE_URL）"
            )
        if self._real_model is None:
            kwargs: dict[str, Any] = {
                "api_key": self.config.openai_api_key,
                "max_retries": 0,
                "timeout": self.config.real_timeout_seconds,
            }
            if self.config.openai_base_url:
                kwargs["base_url"] = self.config.openai_base_url
            client = AsyncOpenAI(**kwargs)
            self._real_model = OpenAIChatCompletionsModel(
                model=str(self.config.openai_model), openai_client=client
            )
        return self._real_model

    async def probe_mcp(self) -> dict[str, Any]:
        if self.mcp_client is None:
            return self.mcp_status
        try:
            tools = await self.mcp_client.discover(
                timeout=self.config.mcp_timeout_seconds
            )
            self.mcp_status = {
                "available": True,
                "checked": True,
                "tools": [tool["name"] for tool in tools],
                "error": None,
            }
        except Exception as exc:  # explicit, non-secret status for the UI
            self.mcp_status = {
                "available": False,
                "checked": True,
                "tools": [],
                "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            }
        return self.mcp_status

    def mode_info(self) -> dict[str, Any]:
        real_verified = bool(self.config.real_verified and self.config.real_configured)
        return {
            "default_mode": self.config.default_mode,
            "modes": [
                {
                    "id": "offline",
                    "label": "离线 · 脚本模型",
                    "available": True,
                    "note": "只验证工具执行路径，不代表模型准确率，也不会产生真实 Token 费用。",
                },
                {
                    "id": "real",
                    "label": "真实模型",
                    "available": self.config.real_configured,
                    "model": self.config.openai_model,
                    "verified": real_verified,
                    "note": (
                        "已配置并完成限定的真实工具链验证（2026-12-28，Bailian DeepSeek Flash）；"
                        "这只是少量合成样例烟测，不是准确率或稳定性评测。"
                        if real_verified
                        else "已配置但尚未在本次环境中记录真实验证；需显式授权并完成调用后才可标记已验证。"
                        if self.config.real_configured
                        else "未配置 OPENAI_API_KEY / OPENAI_MODEL；真实模式未验证。"
                    ),
                },
            ],
            "mcp": self.mcp_status,
            "limits": {
                "max_turns": self.config.max_turns,
                "total_timeout_seconds": self.config.total_timeout_seconds,
                "duplicate_threshold": self.config.duplicate_threshold,
                "max_parallel": self.config.max_parallel,
                "context_char_budget": self.config.context_char_budget,
            },
            "data_version": compute_data_version(self.config.data_dir),
            "upstream": self.runtime.upstream_version,
        }

    async def shutdown(self) -> None:
        await self.runtime.shutdown()
        self.store.close()
