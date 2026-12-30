# MiniAgent

基于 OpenAI Agents SDK 的 Python 智能体执行框架，附带一个可以离线运行的销售分析助手。

在同一个会话里查询销售额、扣除退款、按地区排名，再把结果导出为 CSV。每一步都能在时间线上查看工具调用和计算结果。导出前，系统会保存检查点，等待你确认写入。即使关掉服务，也可以在重启后继续审批。

[快速开始](#快速开始) · [执行流程](docs/design.md) · [依赖与集成](docs/reuse.md) · [测试用例](tests/) · [MIT 许可证](LICENSE)

![地区净销售额排名、退款明细与工具执行时间线](docs/assets/ui-demo.png)

## 快速开始

推荐使用 Python 3.12。以下命令在 Windows PowerShell 中执行，默认使用合成数据和离线脚本模型，无需 API Key。

```powershell
git clone https://github.com/wxb333/MiniAgent.git
cd MiniAgent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m miniagent_app serve
```

打开 [本地工作台](http://127.0.0.1:8000)，在同一个会话中依次发送以下三条消息。

| 输入 | 预期结果 |
| --- | --- |
| 按地区统计已支付金额 | 华东 836.50 元，华南 299.40 元，华北 258.90 元 |
| 扣掉退款，再按净额排名 | 华东 751.80 元，华南 259.45 元，华北 234.00 元 |
| 只看华东并导出报告 | 审批卡片显示华东、净销售额和数据版本。批准后可下载 CSV，拒绝则取消任务 |

[工作台首页](docs/assets/ui-home.png) · [审批卡片](docs/assets/ui-approval.png) · [导出结果](docs/assets/ui-result.png)

**只想跑一遍完整流程？** 在仓库根目录运行下面的命令。演示会自动批准示例导出，核验文件并检查回放前后的事件数。

```powershell
.\.venv\Scripts\python.exe -m miniagent_app demo
```

离线模式用预设规则选择工具，查询、图表生成和文件写入均实际执行。它适合复现上述流程，无法回答任意自然语言问题。

## 执行机制

[执行层](miniagent_runtime/) 管理通用的工具策略与任务状态。[应用层](miniagent_app/) 提供销售指标、DuckDB 查询、Plotly 图表和 FastAPI 服务。两层通过工具注册表连接，另有一个独立的[单位换算示例](miniagent_app/micro_example.py)展示如何接入新工具。

| 环节 | 实现 |
| --- | --- |
| 工具调用 | SDK `Runner` 驱动模型循环。Pydantic 校验输入，运行时限制轮数、执行时间和连续重复调用 |
| 并发与重试 | 显式批次只接收允许并发的只读工具，默认最多同时执行 2 个，按输入顺序返回。只读工具可对瞬时故障有限重试，写操作串行且不自动重试 |
| 多轮会话 | `SQLiteSession` 保存历史。发给模型的上下文按完整用户轮次裁剪，保留工具调用和对应结果 |
| 审批与恢复 | SQLite 在同一事务中保存 `RunState`、审批单和任务状态。批准时核对工具、参数摘要及数据版本，并通过事务避免重复领取 |
| 事件与回放 | FastAPI 通过 SSE 推送事件，支持 `Last-Event-ID` 断点续读。回放只读取已有记录 |
| 销售计算 | DuckDB 先按订单汇总退款，避免多笔退款导致订单金额重复计算。金额使用整数分，表格、图表和 CSV 采用相同口径 |

### 导出中断后会发生什么？

- **等待批准时退出**　重新启动服务，打开历史任务，批准后从检查点继续。
- **文件已写入但数据库尚未确认**　再次处理同一导出时，只有文件内容哈希匹配才会复用。无法确认写入结果时，任务进入 `needs_review`。
- **查看历史结果**　只读回放不会再次调用模型、运行工具或生成文件。

跨进程恢复限于已持久化的审批等待点。系统不支持从任意执行位置续跑。详见[状态迁移与崩溃处理](docs/design.md)。

## 可选配置

要接入兼容 OpenAI Chat Completions 的模型，请将 [.env.example](.env.example) 复制为本地 `.env`，填写 `OPENAI_API_KEY` 和 `OPENAI_MODEL`，按需设置 `OPENAI_BASE_URL`，再将 `MINIAGENT_MODEL_MODE` 改为 `real` 并重启服务。

进程环境变量优先于 `.env`。在线模式会向所配置的服务发送模型输入，可能产生费用。请勿提交凭据或运行数据。默认数据目录为 `var/`，本地服务仅监听回环地址，未提供多用户鉴权。

## 验证

```powershell
# 完整测试
.\.venv\Scripts\python.exe -m pytest -rs

# 在两个独立进程间验证审批恢复
.\.venv\Scripts\python.exe -m pytest tests/test_restart_process.py -v

# 启动本地只读 MCP 服务并检查指标查询
.\.venv\Scripts\python.exe -m miniagent_app mcp-check
```

[跨进程测试](tests/test_restart_process.py) 检查恢复后没有重复调用已完成的分析工具，导出工具只启动一次，最终生成一份 CSV。[审批测试](tests/test_approval_recovery.py) 覆盖并发批准、拒绝、数据版本变化和写入结果不确定的情况。
