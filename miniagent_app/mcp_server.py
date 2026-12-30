"""Trusted local MCP stdio service exposing only read-only metric metadata."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from .analytics import SalesAnalytics


def default_data_dir() -> Path:
    return Path(
        os.environ.get("MINIAGENT_DATA_DIR", Path(__file__).resolve().parent.parent / "data")
    ).resolve()


def build_server(data_dir: str | Path | None = None) -> MCPServer:
    analytics = SalesAnalytics(data_dir or default_data_dir())
    server = MCPServer(
        "miniagent-sales-metrics",
        instructions=(
            "MiniAgent 本地销售指标口径服务。只读：仅暴露 get_metric_definition 与 "
            "get_data_version，不接受路径、SQL 或任意代码。"
        ),
        log_level="ERROR",
    )

    @server.tool(
        name="get_metric_definition",
        description=(
            "读取已支付金额、退款金额、净销售额、销量的中文业务定义与公式。"
            "metric 省略时返回全部指标定义。"
        ),
    )
    async def get_metric_definition(metric: str | None = None) -> dict[str, Any]:
        return analytics.metric_definitions(metric)

    @server.tool(
        name="get_data_version",
        description="返回当前合成销售数据的版本标识，用于审批绑定与审计核对。",
    )
    async def get_data_version() -> dict[str, Any]:
        return {"data_version": analytics.data_version}

    return server


def main() -> None:
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
