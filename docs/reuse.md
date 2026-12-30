# 依赖与集成方式

版本见 [requirements.lock](../requirements.lock)。执行层直接使用 Python 包提供的接口。

| 上游与链接 | 实际版本 | 许可证 | 本项目直接复用 | 本项目自行实现 / 改编 |
|---|---:|---|---|---|
| [OpenAI Agents SDK for Python](https://github.com/openai/openai-agents-python) · [Runner 文档](https://openai.github.io/openai-agents-python/running_agents/) · [人工审批](https://openai.github.io/openai-agents-python/human_in_the_loop/) · [Sessions](https://openai.github.io/openai-agents-python/sessions/) | `openai-agents==0.30.0` | MIT（Copyright (c) 2025 OpenAI） | `Agent`、`Runner.run` 原生工具循环、`FunctionTool`、`result.to_state() / RunState.from_string()`、审批 `interruptions`、`state.approve()/reject()`、`SQLiteSession`、`RunHooks`、`RunConfig`、`set_tracing_disabled`；离线模型使用官方 `agents.testing.ScriptedModel` 与 `ModelStep.respond` | 工具注册/策略/参数校验适配（`registry.py`）、串行与有界批量调度（`scheduler.py`）、业务状态/事件/审批/幂等表（`store.py`）、总时限/重复保护/最终失败语义（`runtime.py`）、上下文完整轮次裁剪（`context.py`） |
| [OpenAI Python SDK](https://github.com/openai/openai-python) | `openai==3.76.1` | Apache-2.0 | `ResponseFunctionToolCall`、`ResponseOutputMessage`、`ResponseOutputText` 作为运行输出项类型；真实适配器使用 `AsyncOpenAI` | 响应项由本项目脚本策略按真实工具观察生成；不调用 Responses/Chat API 的离线路径也在同一个 Runner 下执行 |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) · [MCP 规范](https://modelcontextprotocol.io) | `mcp==2.4.1`（`mcp-types==2.4.1`） | MIT | `mcp.ClientSession`、`mcp.client.stdio.stdio_client`、`StdioServerParameters`；v2 API `mcp.server.mcpserver.MCPServer` 与 `@server.tool` | 仅暴露两个只读工具的本地服务（`mcp_server.py`）；固定命令/白名单环境/超时与清理客户端（`mcp_client.py`）；模型只能通过 `get_metric_definition` 工具代理调用 |
| [FastAPI](https://github.com/fastapi/fastapi) · [Starlette](https://github.com/Kludex/starlette) | `fastapi==0.169.1` · `starlette==1.11.2` | MIT · BSD-3-Clause | ASGI 路由、Pydantic 请求/响应、`StreamingResponse`、`FileResponse`、TestClient | 任务 API、SSE 读取与 `Last-Event-ID` 游标、只读 replay、本地产物下载边界、中文静态页面与原生 JS |
| [Uvicorn](https://github.com/encode/uvicorn) | `uvicorn==0.58.0` | BSD-3-Clause | 本地 ASGI 服务进程 | 只启动于 `127.0.0.1`（CLI 拒绝非回环地址） |
| [Pydantic](https://github.com/pydantic/pydantic) | `pydantic==2.14.4`（core `2.50.5`） | MIT | `BaseModel`、`Field`、JSON Schema 生成、`ValidationError` | 通用参数模型 + 注册时额外字段拒绝；业务工具的参数模型与枚举/Literal 白名单 |
| [DuckDB](https://github.com/duckdb/duckdb) | `duckdb==2.0.1` | MIT（wheel 内许可证文本） | 进程内 DuckDB 执行固定 SQL 模板 | 本地合成订单/退款表、参数绑定、先聚合退款再关联的模板、结果结构统一 |
| [Plotly.py](https://github.com/plotly/plotly.py) | `plotly==7.3.0` | MIT | `graph_objects.Figure` 生成 `to_json()`；`plotly.offline.get_plotlyjs()` 提供本地 JS | 图表从同一份地区汇总行生成；不调用外部 CDN 或 Chart Studio |
| [HTTPX](https://github.com/encode/httpx) | `httpx==0.29.0` | BSD-3-Clause | 测试用 ASGI 客户端路径（经 Starlette TestClient）；真实模型 SDK 使用自己的 `httpx2` 客户端 | API 验证用例 |
| [pytest](https://github.com/pytest-dev/pytest) / [pytest-asyncio](https://github.com/pytest-dev/pytest-asyncio) / [pytest-timeout](https://github.com/pytest-dev/pytest-timeout) | `9.0.2` / `1.5.0` / `2.4.0` | MIT / Apache-2.0 / MIT | 自动化测试运行器 | 验收样例与独立期望值 |
| Python 标准库 | Python 3.12.10 | PSF License | `sqlite3`、`asyncio`、`csv`、`decimal`、`hashlib`、`http` 等 | 状态机、事务、ID、确定路径与幂等文件写法 |
