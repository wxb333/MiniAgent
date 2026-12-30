# 设计说明

## 1. 目标与边界

`miniagent_runtime` 是通用执行层，**不导入销售模块**，也不包含任何销售字段、SQL 或
页面逻辑。它把 OpenAI Agents SDK 的公开能力组合为一个小而可观察的 harness：

- 用官方 `Runner` 执行“模型 → 原生工具调用 → 观察 → 继续/结束”；
- 用 Pydantic 模型的 JSON Schema 描述参数，注册时检查重名并执行保守策略；
- 自己调度普通串行工具与显式只读批量并发、超时、有限重试、取消；
- 用 SQLite 保存业务状态、事件、审批、检查点、幂等产物；
- 用上游 `RunState` 完成人工审批暂停/恢复，但不信任任何未在本地 SQLite 中核验的状态。

上层 `miniagent_app` 只做业务装配：本地合成销售数据、固定查询模板、离线脚本策略、
受控 MCP 只读服务、FastAPI/SSE 与中文页面、单位换算微型示例。

```mermaid
flowchart LR
    U[用户 / API / CLI] --> R[AgentRuntime]
    R -->|同一会话历史| S[(SDK SQLiteSession)]
    R -->|running/events/approval/checkpoint/artifact| B[(业务 SQLite)]
    R -->|Runner.run, 原生 tool calls| A[OpenAI Agents SDK]
    A -->|Model 接口| M[离线 ScriptedModel 或真实适配器]
    A -->|FunctionTool 回调| T[ToolRegistry + ToolScheduler]
    T -->|只读固定模板| D[SalesToolset / DuckDB]
    T -->|仅批准后的写| E[export_report 幂等导出]
    T -->|固定 stdio 子进程| C[MCP 指标口径服务]
    E --> F[artifacts/reports/*.csv]
    B --> W[FastAPI SSE / replay]
    R -->|RunHooks 安全摘要| B
```

## 2. 权威来源（单一事实源）

| 状态 | 唯一权威 | 说明 |
|---|---|---|
| 模型对话的原始消息 | SDK `SQLiteSession` 的 `agent_sessions` / `agent_messages` 表 | 每次 run 把 `session_id` 与同一个 SQLite 文件交给官方 `SQLiteSession`；不在事件/审批表重复保存消息正文 |
| 任务生命周期 | `Store.runs` | 七状态、终止原因、有限摘要、最终回答（仅成功）、开始/结束时间、当前事件序号 |
| 审计事件 | `Store.events` | `(run_id, seq)` 主键；追加只增；`runs.event_seq` 在同事务递增 |
| 待审批与决定 | `Store.approvals` | 与 `run_id + tool_call_id` 绑定；唯一一行、可 CAS 决定；检查点在同一事务写入 |
| 审批恢复状态 | `Store.checkpoints` | SDK `RunState.to_string()` + 检查点版本 + 上游 SDK 版本；只在本地可信 SQLite 读取 |
| 写产物 | `Store.artifacts` + 真实文件 | 幂等键、确定相对路径、内容哈希、大小、`writing/written/uncertain`；下载只暴露 `written` |
| 模型视图 | 由 `BudgetingInputFilter` 每次从 Session 视图派生的临时列表 | 裁剪不写回 Session；不改变原始历史 |

这是单机、单服务进程设计。不使用 SDK 的远程 Sessions、Response ID 延续或托管
Conversation，避免把本地审批状态与远端记录混成一个状态源。

## 3. 运行流程与状态迁移

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户/API
    participant RT as AgentRuntime
    participant DB as SQLite Store
    participant SDK as Agents SDK Runner
    participant T as Tool/Scheduler
    U->>RT: create_run(question, session_id, mode)
    RT->>DB: create_run + run_queued 事件（事务）
    RT->>DB: claim_run_for_execution: queued→running
    RT->>SDK: Runner.run(agent, question, session, hooks,...)
    loop 原生工具循环
        SDK->>RT: guarded model response
        RT->>T: FunctionTool 校验/策略/执行
        T-->>SDK: JSON 观察或结构化错误
        SDK->>SDK: 将工具观察送回模型
    end
    SDK-->>RT: RunResult（final output 或 interruptions）
    alt 有需要审批的写调用
        RT->>DB: suspend_for_approval 事务：checkpoint + approval + waiting_approval + 事件
        Note over RT,DB: 进程可安全退出；不持有模型或数据库连接于检查点
        U->>RT: approve / reject
        RT->>DB: BEGIN IMMEDIATE 原子领取审批、校验数据版本、置 queued
        U-->>RT: 新的执行请求
        RT->>DB: queued→running
        RT->>SDK: RunState.from_string(...); state.approve(...); Runner.run(state+session)
        SDK->>T: 被批准的工具（执行前再次核对绑定）
    end
    RT->>DB: succeeded / failed / cancelled / needs_review + 终态事件
```

合法状态迁移（`miniagent_runtime/models.py`）：

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    queued --> cancelled
    queued --> needs_review
    running --> waiting_approval
    running --> succeeded
    running --> failed
    running --> cancelled
    running --> needs_review
    waiting_approval --> queued: 批准（绑定校验通过）
    waiting_approval --> cancelled: 拒绝或用户取消
    waiting_approval --> needs_review: 数据版本失效/重启异常
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
    needs_review --> [*]
```

终态不可再迁移。所有迁移先经过 `can_transition`/`ALLOWED_TRANSITIONS` 检查，再在同一
`BEGIN IMMEDIATE` 事务内 `UPDATE ... WHERE run_id=? AND status=?` 做 CAS；事务内同时
追加对应事件，因此不会出现“状态已变但事件未写”的半截审计（检查点暂停态用专门的
`suspend_for_approval` 事务）。状态在事件之前被独立读取时也不会给出虚假的终态。

启动时 `recover_interrupted_runs()` 只处理遗留的 `queued/running`：写入
`needs_review` 与 `process_interrupted`；`waiting_approval` 保留，等待人工决定。
这比把任意运行中的 Message 拼回模型更保守，避免重复副作用。

## 4. 模型、工具与调度边界

### 4.1 参数、权限与 Schema

- 工具注册使用 `ToolDescriptor(name, description, args_model, handler, policy)`；
  名字必须匹配 `[A-Za-z_][A-Za-z0-9_]{0,63}`、未保留、未重复。
- 参数由 Pydantic 生成 Schema，并在执行前 `model_validate`；即使参数模型默认忽略
  未知字段，注册层也显式拒绝不在 `model_fields` 的平铺额外字段（`extra_forbidden`）。
- 未知工具返回 `ok=false, error.type=unknown_tool`；也可在 Runner 配置中允许把错误
  回传给模型并记录 `model_tool_rejected`，最终若未通过后续有效工具获得进展，任务仍
  不能成功。
- 权限校验在 handler 之前（同步或异步 authorizer）；默认 fail-closed。
- **策略默认值保守**：`read_only=False`、`concurrency_safe=False`、`max_retries=0`、
  需要审批。写工具必须 `needs_approval=True`、不能并发、不能配置自动重试；声明错误
  组合在 `ToolPolicy.__post_init__` 直接抛错。

### 4.2 为什么用 `analyze_batch`

SDK 的正常原生调度并不是本项目可依赖的“独立任务有界并发”策略：同一模型响应里
可能一次返回多个工具请求，而 `gather` 全部工具会违反“存在依赖或写操作时串行”的
约束。因此保持原生工具 Schema 和 SDK 循环不变，额外提供一个显式的原生工具
`analyze_batch`，其输入是若干 `{tool, arguments}`。

- 准入必须每一项都已在注册表声明 `read_only=True AND concurrency_safe=True`；
  任何写工具、依赖型/串行只读工具、未知工具、坏参数都会**在启动任何一项之前**被拒绝。
- 准入后用 `asyncio.Semaphore(max_concurrency)` 限制；默认 2，可配置。
- 每个子任务有由父调用 ID 派生的唯一 `tool_call_id`（如 `call-abc:2`）；结果槽按
  输入顺序固定，完成先后不影响顺序；每个子结果单独结构化保存在 `results`。
- `ToolScheduler.peak_active` 与 `scheduler_active_changed` 事件记录峰值；验收测试用
  `asyncio.Event` 屏障证明三个任务、上限二时峰值恰为二，并让先进入的慢任务最后完成。
- 普通工具回调由 run 级 `asyncio.Lock` 串行；`analyze_batch` 的实现只调用
  `execute_batch`，不会把其他普通调用塞进内部 `gather`。

### 4.3 超时、重试与取消

- 单工具 timeout 用 `asyncio.wait_for(handler(...), timeout_seconds)`；超时结果
  `error.type=timeout`。总时限用 `asyncio.wait_for(Runner.run(...), total_timeout_seconds)`。
  总时限作用于一次实际执行段，不包含等待人工审批的墙钟时间。
- **只重试只读工具**的 `TransientToolError`（或 timeout 且该工具只读），次数由
  `max_retries` 限定，等待 `backoff_base_seconds * 2**(attempt-1)`；写错误与永久错误
  不重试。SDK 的工具边界没有另设重试/超时；真实模型客户端 `max_retries=0`，避免叠加。
- 取消：运行中任务取消 → 取消 Runner/子任务；调度器发出 `tool_cancelled`，`finally`
  释放 Semaphore 配额并递减活跃计数。waiting_approval/queued 任务没有执行器时，直接
  CAS 为 cancelled 并作废 pending 审批，不会重新拉起模型。
- 阻塞函数限制：若未来用 `asyncio.to_thread` 包装阻塞查询，取消只能取消等待它的
  协程，不能强制停止已经运行的线程。当前销售工具中的同步查询也可能阻塞事件循环。

### 4.4 无进展重复保护

`GuardedModel` 包装真实或脚本 `Model` 的公开 `get_response`：在 SDK 收到模型响应
**之前**检查原生 `function_call` 输出。以 `(tool_name, canonical_json(arguments))`
为键；连续完全相同的请求计数在 `duplicate_threshold` 内允许执行，超过阈值时在工具
执行前抛 `DuplicateNoProgressError`，任务 `failed`，原因
`duplicate_no_progress`。一次不同的调用会重置连续计数；这不是语义相似度或模型私有
推理检测，仅作保守的机械预算保护。`max_turns` 由 SDK Runner 的公开参数控制，
`MaxTurnsExceeded` 映射为 `max_turns_exceeded`，不以模型自然语言为终态依据。

## 5. 失败语义与“不能把失败说成成功”

`_RunTracker.failed_required` 记录当前仍未由同工具后续成功修复的必需工具失败集合；
`unknown_tools` 记录尚未被后续有效成功覆盖的未知工具请求；`uncertain` 是粘性标记。
当前失败记录按工具名区分。同一个工具先后查询不同地区时，后一次成功可能清除前一个地区的失败记录。
在 Runner 返回最终文字时按以下优先顺序决定终态：

1. `uncertain=True`（例如不确定的导出写入）→ `needs_review`，不保存 `final_answer`；
2. 必需失败或未解决未知工具 → `failed` / `required_tool_failed`，**不保存模型文字**；
3. 否则 `succeeded`，保存最终回答。

工具错误类型：`invalid_arguments`（Pydantic 详情但无原值回显）、`unknown_tool`、
`permission_denied`、`timeout`、`cancelled`、`transient_error`、`permanent_error`、
`uncertain_write`、`output_budget_exceeded`。错误事件不写异常原始消息或密钥；未知
异常只记类型名。单个批量子任务失败时 `results` 仍保留所有已完成项及坏项的 slots，
`batch_finished` 显示 completed/missing；若属必需步骤，整体仍不能成功。

## 6. 会话与上下文预算

- 持久化原消息使用官方 `SQLiteSession(session_id, db_path)`；两个会话只有相同的
  SQLite 文件但不同的 `session_id` 行，验收检查彼此看不到对方的问题/回答。
- `RunConfig.call_model_input_filter` 接收 SDK 的 `CallModelData`，`BudgetingInputFilter`
  只返回新的 `ModelInputData`。它以 `role=user` 开始切完整轮次，保留开头的 system/
  developer 前缀和最近完整轮次；若一条最新轮次本身超出预算，宁可显式标记
  `over_budget=true` 也不切断工具调用/结果对。
- 裁剪报告 `context_trimmed` 进入事件；原 Session 行数不变（集成测试三轮仍为 12 条，
  且原历史 `function_call` 与 `function_call_output` call_id 完全配对）。
- `model_started.estimated_input_tokens = ceil(json_chars/4)` 是界面估算；真正
  provider 返回的 `model_finished.usage` 单独累加。离线 `ScriptedModel` 的 token 为
  0，不会把估算值伪称真实账单用量。

## 7. 审批、检查点与写入幂等

### 7.1 绑定与原子领取

发起审批时从 SDK `ToolApprovalItem` 的公开 `raw_item` 读取 `call_id/name/arguments`，
保存：

- `run_id`、`tool_call_id`、`tool_name`；
- 规范化参数的 `args_json` 与 `args_sha256`（键排序、无多余空白、Unicode 不转义）；
- 数据版本 `data_version`：销售文件内容的 SHA-256 前缀；
- `idempotency_key = sha256(run_id | tool_call_id | args_sha256 | data_version)`；
- 当前 `RunState.to_string()` 的检查点与上游版本。

上面这些值由 `Store.suspend_for_approval` 在一个 `BEGIN IMMEDIATE` 事务中落盘，同时
`running → waiting_approval` 并追加 `checkpoint_saved` / `approval_requested`。
检查点没有 API Key、模型对象、数据库连接；从数据库加载时由运行时重建模型、工具和
Session，再用 `RunState.from_string(agent, state_json)`。`RunState` 来自本地可信
SQLite，不接收外部请求传入的状态 blob。

`claim_approval` 在一个事务中检查 `approvals.status=pending` 且任务
`waiting_approval`，对 `approve` 再核对当前数据版本。成功才把审批置
`approved/rejected`、任务置 `queued/cancelled`；否则抛 `ApprovalConflictError`。
SQLite 写锁与 `WHERE status=pending` 更新使并发批准只有一个生效（测试同时用
asyncio 调用与两个独立 SQLite 连接的线程屏障验证）。

恢复前再核对中断的 `call_id/name/参数 SHA/数据版本` 与审批单一致；执行写 handler 前
再次查有效审批与当前版本，双重防护在领取后数据又变化的竞态。失配 → `needs_review`，
不执行写。拒绝只走 `approval_rejected + run_cancelled`，不恢复 Runner，不生成文件。

```mermaid
sequenceDiagram
    participant A as 进程 A（暂停）
    participant DB as SQLite 文件
    participant B as 进程 B（批准）
    A->>DB: 保存检查点 + approval(pending) + waiting_approval（同一事务）
    A-->>A: 退出；不保留模型/工具/Session 内存状态
    Note over DB: 唯一可信恢复来源
    B->>DB: BEGIN IMMEDIATE claim_approval(pending→approved; waiting→queued)
    B->>DB: claim_run_for_execution(queued→running)
    B->>DB: load_checkpoint + 绑定/数据版本核验
    B->>B: 重建模型/工具/SQLiteSession；RunState.from_string
    B->>B: state.approve(interruption)；Runner.run(state, session)
    B->>DB: export_report 写入意图 → 文件 → written → succeeded
    Note over B: 不重跑审批前已完成的 region_summary
```

### 7.2 导出写入的崩溃窗口

实现位于 `miniagent_app/sales_tools.py`：

1. 由已核验审批的 `idempotency_key` 得到固定相对路径
   `reports/report-{key}.csv`（不接受模型提供的路径）。
2. 先 `begin_artifact` 写 `writing` 意图（幂等键唯一、返回 `newly_created` 标记）。
3. 内容由固定模板的同一地区汇总生成；写临时文件、`flush` + `fsync`、`os.replace`，
   再校验最终文件 SHA-256，最后才把 DB 状态标 `written`。
4. 存在旧记录时：
   - `written` 且文件哈希匹配 → 直接返回同一产物，不重写；
   - 旧 `writing` 但文件不存在 → **不能确认**是“崩溃前未写”还是别的情况，标
     `uncertain`，抛 `UncertainWriteError`，任务 `needs_review`，不自动重试；
   - 旧 `writing/written` 且文件存在且哈希/大小完全匹配 → 接管为 `written`（可证明
     等价产物），返回 `reused=true`；不匹配则 `uncertain`，不覆盖。
5. 同一幂等键但内容哈希/大小/路径不同 → `uncertain`，拒绝对既有文件覆盖。
6. 写入过程中任何异常：清理临时文件；若最终文件可哈希验证则接管，否则标
   `uncertain`，不自动再次执行。写工具策略 `max_retries=0`，调度器不会重试。

因此“并发批准只一次”“重复提交只读回放”“跨进程重启”都不会产生第二份文件；数据库与
文件不一致时优先暂停核查而不是乐观重写。

## 8. 事件、SSE 与只读回放

- `Store.append_event` 在事务中把 `runs.event_seq` +1 并用该值插入
  `events(run_id, seq, type, ts, duration_ms, payload_json)`；事件 seq 是每 run 单调
  且唯一的断点游标。载荷只包含安全摘要/允许公开的工具观察；不存模型私有思维链、
  SQL 原文、原始数据行或完整用户原文。`question_summary` 只保留至多 36 字符加省略。
- HTTP 事件 JSON 同时给出 `event_id = "{run_id}:{seq}"`，明确区别于 `session_id`、
  `run_id` 与 `tool_call_id`；SSE 的 `id:` 与断点续读仍使用数字 seq。
- SSE `/api/runs/{run_id}/stream?after=N` 支持查询 `after` 或浏览器
  `Last-Event-ID`（取较大值）；响应是 `retry: 1000` + 每条 `id: seq` + `data: JSON`。
  没有新事件时轮询 SQLite（0.15s），终态且无新事件后发 `stream_end` 并关闭。
- **断开页面不取消任务**：SSE 生成器只是只读数据库；`request.is_disconnected()` 或
  客户端关闭不会触发 `cancel_run`。重连从最后 seq 补发，不重复执行。
- `GET /api/runs/{id}/replay` 只 SELECT 数据并计数已有事件，不调用 `Runner`、工具或
  写文件。测试比较回放前后的 `event_counts` 以及 `model_started/tool_started`，均不变。
  页面回放模式禁用审批按钮，但按钮的禁用不是安全边界——服务端仍只通过审批 API 改变
  状态。

```mermaid
sequenceDiagram
    participant P as 浏览器
    participant API as FastAPI SSE
    participant DB as events 表
    participant RT as AgentRuntime
    P->>API: GET stream?after=17
    loop 每 0.15s
        API->>DB: SELECT seq>cursor ORDER BY seq
        DB-->>API: 新事件或空
        API-->>P: id/seq + data
    end
    Note over P: 网络中断；重连带 Last-Event-ID=最后序号
    P->>API: GET stream (Last-Event-ID: 29)
    API->>DB: SELECT seq>29
    Note over RT: 无任何调用发生（不经过 Runner/工具）
```

## 9. 数据口径与同源结果

合成数据位于 [data/orders.json](../data/orders.json) 与
[data/refunds.json](../data/refunds.json)：12 个订单（10 paid、1 unpaid、1 cancelled）
和 9 笔退款。金额全部为整数分；`orders.amount_cents == quantity * unit_price_cents`，
读取时校验。

- **已支付金额**：仅 `status='paid'` 的 `amount_cents` 之和；unpaid/cancelled 不计。
- **退款金额**：先在 `refunds` 按 `order_id` 做 `SUM(amount_cents)`，再与 paid 订单
  LEFT JOIN 一次。`O001` 有 2 笔退款、`O005` 有 2 笔退款；若不是先聚合，订单金额会
  被重复计入。
- **净销售额**：已支付金额 − 退款金额。不是利润，未扣成本/税费/履约；不是退款后的
  实收流水。
- **销量**：paid 订单的 `quantity` 之和，退款不改变该口径；与已支付金额/净销售额分开
  标注。
- 排名固定规则：所选指标降序，并列按 `product_id` 升序（地区按名称升序作稳定兜底）。
  地区/商品筛选值是绑定参数，SQL 文本固定；无模型生成 SQL 或任意字段排序。

硬编码人工期望在 `tests/test_data_analytics.py`（例如总已支付 139480 分、总退款
14955 分、总净额 124525 分；商品净额 P002 70640、P001 30945、P003 22940），不是
由被测 SQL 生成。区域汇总、图表、CSV 都调用同一个固定模板；测试断言图表的 rows
与表格 rows 完全相同，CSV 行和人类可读元一致。

## 10. 接口与安全边界

- 默认/唯一允许的 CLI 服务 host 是回环（127.0.0.1/localhost/::1）；没有 CORS 到远端。
- 任务/审批接口没有账户体系，这是本地单用户首版；不声称生产级认证授权。
- 导出 API 只在 `Store.artifacts.status=written` 时读取
  `artifact_dir` 内解析后仍位于 root 的相对路径，并检查文件存在；不会接收模型或用户
  传入的绝对路径。
- MCP 子进程命令、参数、cwd、环境白名单固定在本地代码；只暴露
  `get_metric_definition(metric)` 与 `get_data_version()`；不提供 Shell、任意代码、
  任意 SQL/DB 写入/任意文件路径。它是进程边界与权限白名单，不是容器沙箱。
- Trace/遥测关闭：`set_tracing_disabled(True)`、`RunConfig(tracing_disabled=True,
  trace_include_sensitive_data=False)`；真实客户端不读用户级配置，密钥只从环境变量
  在建模型时使用，不写入事件、检查点或日志。

## 11. 取舍与已知限制

- 一个检查点只支持一个待审批写操作；多个中断时保存检查点后置 `needs_review`，不
  自动合并或自动逐个批准。首版的写入入口只有 `export_report`。
- 审批恢复只支持 `waiting_approval`；其他运行中中断不做指令级续跑。
- 不实现模型输出摘要压缩；只做完整轮次裁剪。字符/token 估算是近似值，不用于费用
  结算。
- 并发与持久化是单机单进程适用；SQLite 事务/唯一键处理跨进程/线程竞争，但不宣称
  分布式租约、多副本一致性或高可用。
- 离线脚本只验证执行流程。在线模型的工具选择、准确率和延迟需要独立评测。
- 已验证的运行环境为 Windows 和 Python 3.12。详见[依赖与集成方式](reuse.md)。
