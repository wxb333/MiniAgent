/* MiniAgent 原生浏览器客户端：无构建步骤、无外部网络依赖。 */
(() => {
  "use strict";

  const EXAMPLES = [
    "按地区统计已支付金额",
    "扣掉退款，再按净额排名",
    "只看华东并导出报告",
    "并行核对华东、华北、华南的净销售额",
    "净销售额最高的商品",
    "画一张各地区净销售额柱状图",
    "销量前3名的商品",
    "看看数据结构",
  ];
  const TERMINAL = new Set(["succeeded", "failed", "cancelled", "needs_review"]);
  const STATUS_LABELS = {
    queued: "排队中",
    running: "运行中",
    waiting_approval: "等待审批",
    succeeded: "已完成",
    failed: "失败",
    cancelled: "已取消",
    needs_review: "待人工核查",
  };
  const METRIC_LABELS = {
    paid_amount: "已支付金额",
    refund_amount: "退款金额",
    net_sales: "净销售额",
    quantity: "销量",
  };
  const TERMINAL_REASONS = {
    max_turns_exceeded: "达到最大模型轮次",
    deadline_exceeded: "超过任务总时限",
    duplicate_no_progress: "相同工具与参数重复且没有进展",
    required_tool_failed: "必需工具失败",
    model_configuration_error: "模型配置不可用",
    model_error: "模型调用失败",
    internal_error: "运行时内部错误",
    cancelled_by_user: "用户取消",
    approval_rejected: "人工拒绝导出",
    stale_approval: "数据版本变化，旧审批已失效",
    uncertain_write: "写入结果不确定，已暂停核查",
    approval_binding_mismatch: "审批绑定信息不匹配",
    checkpoint_missing: "缺少可信检查点",
    checkpoint_has_no_interruption: "检查点没有待审批调用",
    checkpoint_serialization_failed: "检查点序列化失败",
    multiple_approvals_unsupported: "检查点包含多个待审批操作，需人工核查",
    process_interrupted: "进程中断，未自动恢复",
    orphaned_running_task: "执行进程不在，无法安全续跑",
    approval_missing: "找不到已批准记录",
  };
  const RESULT_FIELDS = {
    region_summary: ["region", "paid_amount", "refund_amount", "net_sales", "order_count"],
    product_rank: ["rank", "product_name", "quantity", "net_sales"],
  };

  const state = {
    config: null,
    sessions: [],
    sessionRuns: [],
    sessionId: null,
    runId: null,
    run: null,
    events: [],
    lastSeq: 0,
    source: null,
    pendingApproval: null,
    approvals: [],
    artifacts: [],
    results: [],
    mode: "offline",
    loading: false,
    decisionsInFlight: false,
    replayMode: false,
    currentQuestion: "",
    toastTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    form: $("questionForm"),
    input: $("questionInput"),
    submit: $("submitBtn"),
    submitLabel: $("submitLabel"),
    modeOffline: $("modeOffline"),
    modeReal: $("modeReal"),
    modeBadge: $("modeBadge"),
    modeHint: $("modeHint"),
    exampleList: $("exampleList"),
    sessionList: $("sessionList"),
    sessionCount: $("sessionCount"),
    runHistoryWrap: $("runHistoryWrap"),
    runHistory: $("runHistory"),
    newSession: $("newSessionBtn"),
    workspace: $("workspace"),
    questionDisplay: $("questionDisplay"),
    statusChip: $("statusChip"),
    replayTag: $("replayTag"),
    refreshBtn: $("refreshBtn"),
    replayBtn: $("replayBtn"),
    cancelBtn: $("cancelBtn"),
    runIdText: $("runIdText"),
    sessionIdText: $("sessionIdText"),
    runTimeText: $("runTimeText"),
    streamState: $("streamState"),
    statusNotice: $("statusNotice"),
    approvalHost: $("approvalHost"),
    approvalBody: $("approvalBody"),
    answerCard: $("answerCard"),
    answerModeBadge: $("answerModeBadge"),
    finalAnswer: $("finalAnswer"),
    resultsHost: $("resultsHost"),
    timeline: $("timeline"),
    timelineToggle: $("timelineToggle"),
    chartCard: $("chartCard"),
    chart: $("chart"),
    runFacts: $("runFacts"),
    dataVersionText: $("dataVersionText"),
    toast: $("toast"),
  };

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function timeLabel(iso) {
    if (!iso) return "—";
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return iso;
    return date.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  }

  function shortHash(value, head = 12) {
    if (!value) return "—";
    return value.length > head ? `${value.slice(0, head)}…` : value;
  }

  function labelMetric(metric) {
    return METRIC_LABELS[metric] || metric || "—";
  }

  function labelReason(reason) {
    return TERMINAL_REASONS[reason] || reason || "未提供原因";
  }

  class ApiError extends Error {
    constructor(message, status, payload) {
      super(message);
      this.name = "ApiError";
      this.status = status;
      this.payload = payload;
    }
  }

  async function api(path, options = {}) {
    const init = { ...options, headers: { ...(options.headers || {}) } };
    if (init.body && !init.headers["Content-Type"]) {
      init.headers["Content-Type"] = "application/json";
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (error) {
      throw new ApiError("无法连接本地服务，请确认 uvicorn 仍在运行。", 0, null);
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }
    if (!response.ok) {
      const detail = payload && payload.detail !== undefined ? payload.detail : payload;
      let message = `请求失败（HTTP ${response.status}）`;
      if (typeof detail === "string") message = detail;
      else if (detail && typeof detail.message === "string") message = detail.message;
      else if (detail && typeof detail.detail === "string") message = detail.detail;
      else if (detail) {
        try {
          message = JSON.stringify(detail);
        } catch (error) {
          message = message;
        }
      }
      throw new ApiError(message, response.status, payload);
    }
    return payload;
  }

  function showToast(message, type = "") {
    if (!els.toast) return;
    els.toast.textContent = message;
    els.toast.className = `toast ${type}`.trim();
    els.toast.hidden = false;
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      els.toast.hidden = true;
    }, 4800);
  }

  function saveLocal() {
    try {
      if (state.sessionId) localStorage.setItem("miniagent.sessionId", state.sessionId);
      else localStorage.removeItem("miniagent.sessionId");
      if (state.runId) localStorage.setItem("miniagent.runId", state.runId);
      else localStorage.removeItem("miniagent.runId");
    } catch (error) {
      /* localStorage is optional */
    }
  }

  function loadLocal(key) {
    try {
      return localStorage.getItem(key);
    } catch (error) {
      return null;
    }
  }

  function setBusy(busy) {
    state.loading = busy;
    els.submit.disabled = busy;
    els.submitLabel.textContent = busy ? "分析中…" : "开始分析";
  }

  function setStreamState(label, tone = "") {
    els.streamState.textContent = label;
    els.streamState.className = `stream-state ${tone}`.trim();
  }

  function closeStream() {
    if (state.source) {
      try {
        state.source.close();
      } catch (error) {
        /* ignore */
      }
      state.source = null;
    }
  }

  // ------------------------------------------------------------- mode/config
  function updateModeUi() {
    if (!state.config) return;
    const info = state.config.modes.find((item) => item.id === state.mode);
    const isReal = state.mode === "real";
    els.modeOffline.classList.toggle("active", !isReal);
    els.modeReal.classList.toggle("active", isReal);
    els.modeBadge.textContent = isReal ? "真实模型" : "离线 · 脚本模型";
    els.modeBadge.className = `mode-badge ${isReal ? "real" : "offline"}`;
    const offline = state.config.modes.find((item) => item.id === "offline");
    els.modeHint.innerHTML = `<strong>当前：${esc(info ? info.label : "离线")}。</strong> ${esc(info ? info.note : offline.note)} 所有模式的工具结果都来自真实执行，但不等于模型准确率评测。`;
    if (state.run && !state.replayMode) els.answerModeBadge.textContent =
      state.run.mode === "real" ? "真实模型 · 同一条执行路径" : "离线脚本模型 · 数值来自工具观察";
  }

  function configureModes() {
    const offline = state.config.modes.find((item) => item.id === "offline");
    const real = state.config.modes.find((item) => item.id === "real");
    els.modeOffline.disabled = !(offline && offline.available);
    els.modeReal.disabled = !(real && real.available);
    els.modeReal.title = real ? real.note : "真实模型不可用";
    if (state.mode === "real" && !(real && real.available)) state.mode = "offline";
    updateModeUi();
  }

  function chooseMode(mode) {
    const info = state.config.modes.find((item) => item.id === mode);
    if (!info || !info.available) {
      showToast(info ? info.note : "该模式不可用", "error");
      return;
    }
    state.mode = mode;
    updateModeUi();
  }

  // ------------------------------------------------------------- session/side
  async function loadSessions() {
    try {
      const data = await api("/api/sessions");
      state.sessions = data.sessions || [];
      renderSessions();
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  function renderSessions() {
    els.sessionCount.textContent = String(state.sessions.length);
    if (!state.sessions.length) {
      els.sessionList.innerHTML = '<div class="empty-side">还没有会话。输入一个问题开始第一次分析。</div>';
      return;
    }
    els.sessionList.innerHTML = state.sessions.map((session) => `
      <button type="button" class="session-item ${session.session_id === state.sessionId ? "active" : ""}" data-session="${esc(session.session_id)}" title="${esc(session.title)}">
        <span class="session-title">${esc(session.title || "未命名会话")}</span>
        <span class="session-meta">${esc(timeLabel(session.updated_at))} · ${esc(session.run_count)} 次运行</span>
      </button>`).join("");
    els.sessionList.querySelectorAll(".session-item").forEach((button) => {
      button.addEventListener("click", () => selectSession(button.dataset.session));
    });
  }

  async function selectSession(sessionId) {
    state.sessionId = sessionId;
    saveLocal();
    renderSessions();
    await loadSessionRuns(sessionId);
  }

  async function loadSessionRuns(sessionId) {
    if (!sessionId) {
      state.sessionRuns = [];
      els.runHistoryWrap.hidden = true;
      return;
    }
    try {
      const data = await api(`/api/sessions/${encodeURIComponent(sessionId)}/runs`);
      state.sessionRuns = data.runs || [];
      renderRunHistory();
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  function renderRunHistory() {
    if (!state.sessionRuns.length) {
      els.runHistoryWrap.hidden = true;
      return;
    }
    els.runHistoryWrap.hidden = false;
    els.runHistory.innerHTML = state.sessionRuns.map((run) => `
      <button type="button" class="history-item ${run.run_id === state.runId ? "current" : ""}" data-run="${esc(run.run_id)}" title="只读回放此任务">
        <span class="status-dot ${esc(run.status)}"></span>
        <span class="history-copy">
          <strong>${esc(run.question_summary || "任务")}</strong>
          <small>${esc(STATUS_LABELS[run.status] || run.status)} · ${esc(timeLabel(run.created_at))}</small>
        </span>
      </button>`).join("");
    els.runHistory.querySelectorAll(".history-item").forEach((button) => {
      button.addEventListener("click", () => replayRun(button.dataset.run));
    });
  }

  function startNewSession() {
    closeStream();
    state.sessionId = null;
    state.runId = null;
    state.run = null;
    state.events = [];
    state.results = [];
    state.lastSeq = 0;
    state.pendingApproval = null;
    state.approvals = [];
    state.artifacts = [];
    state.replayMode = false;
    state.currentQuestion = "";
    state.sessionRuns = [];
    els.workspace.hidden = true;
    els.runHistoryWrap.hidden = true;
    els.input.value = "";
    saveLocal();
    renderSessions();
    setStreamState("等待开始");
    els.input.focus();
  }

  // ------------------------------------------------------------- workspace
  function showWorkspace() {
    els.workspace.hidden = false;
  }

  function clearVisualsForNewRun() {
    state.events = [];
    state.results = [];
    state.lastSeq = 0;
    state.pendingApproval = null;
    state.approvals = [];
    state.artifacts = [];
    state.replayMode = false;
    els.timeline.innerHTML = "";
    els.resultsHost.innerHTML = "";
    els.chartCard.hidden = true;
    els.chartCard.classList.remove("has-chart");
    if (window.Plotly) {
      try { window.Plotly.purge("chart"); } catch (error) { /* ignore */ }
    }
    renderAll();
  }

  function renderAll() {
    renderWorkspaceHeader();
    renderNotice();
    renderAnswer();
    renderApproval();
    renderTimeline();
    renderResults();
    renderFacts();
    updateModeUi();
  }

  function renderWorkspaceHeader() {
    const run = state.run;
    if (!run) return;
    const status = run.status || "queued";
    els.questionDisplay.textContent = state.currentQuestion || run.question_summary || "本轮分析";
    els.statusChip.textContent = STATUS_LABELS[status] || status;
    els.statusChip.className = `status-chip ${status}`;
    els.runIdText.textContent = run.run_id;
    els.sessionIdText.textContent = run.session_id;
    els.runTimeText.textContent = run.finished_at
      ? `${timeLabel(run.created_at)} → ${timeLabel(run.finished_at)}`
      : `开始于 ${timeLabel(run.created_at)}`;
    els.cancelBtn.hidden = !["queued", "running", "waiting_approval"].includes(status);
    els.replayTag.hidden = !state.replayMode;
  }

  function renderNotice() {
    const run = state.run;
    if (!run) {
      els.statusNotice.hidden = true;
      return;
    }
    const status = run.status;
    let text = "";
    let tone = "";
    if (status === "running" || status === "queued") {
      text = "任务正在执行。页面断开只会影响事件显示，不会重新执行任务；重新连接会从最后事件序号续读。";
    } else if (status === "waiting_approval") {
      text = "任务已保存检查点并暂停：只有批准后才会继续；拒绝不会生成文件。等待人工审批不占用模型轮次或执行时限。";
      tone = "review";
    } else if (status === "failed") {
      const reason = labelReason(run.terminal_reason);
      const extra = run.error && run.error.message ? `：${run.error.message}` : "";
      text = `任务失败 · ${reason}${extra}。失败状态不会展示为成功报告；已完成的部分保留在执行时间线中。`;
      tone = "fail";
    } else if (status === "cancelled") {
      text = `任务已取消 · ${labelReason(run.terminal_reason)}。没有新的写入会被自动执行。`;
      tone = "fail";
    } else if (status === "needs_review") {
      text = `运行已暂停，等待人工核查 · ${labelReason(run.terminal_reason)}。运行时不会自动重试不确定的写入或从任意指令位置恢复。`;
      tone = "review";
    } else if (status === "succeeded" && state.replayMode) {
      text = "这是历史任务的只读回放。回放只从 SQLite 读取事件，不调用模型、不调用工具、不写文件。";
      tone = "ok";
    }
    els.statusNotice.hidden = !text;
    els.statusNotice.className = `status-notice ${tone}`.trim();
    els.statusNotice.textContent = text;
  }

  function renderAnswer() {
    const run = state.run;
    if (!run || run.status !== "succeeded" || !run.final_answer) {
      els.answerCard.hidden = true;
      return;
    }
    els.answerCard.hidden = false;
    els.finalAnswer.textContent = run.final_answer;
    els.answerModeBadge.textContent = run.mode === "real"
      ? "真实模型 · 同一条执行路径"
      : "离线脚本模型 · 数值来自工具观察";
  }

  function humanArgument(key, value) {
    if (value === null || value === undefined) return "全部地区";
    if (key === "metric") return `${labelMetric(value)}（${value}）`;
    if (key === "format") return "CSV";
    if (key === "region") return String(value);
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }

  function renderApproval() {
    const approval = state.pendingApproval;
    const run = state.run;
    if (!approval || !run || run.status !== "waiting_approval") {
      els.approvalHost.hidden = true;
      els.approvalBody.innerHTML = "";
      return;
    }
    els.approvalHost.hidden = false;
    const args = approval.args_preview || {};
    const fields = Object.entries(args).map(([key, value]) => `
      <div class="approval-field">
        <span>${esc(key === "metric" ? "指标" : key === "region" ? "地区" : key === "format" ? "格式" : key)}</span>
        <strong>${esc(humanArgument(key, value))}</strong>
      </div>`).join("");
    const readonly = state.replayMode;
    els.approvalBody.innerHTML = `
      <div class="approval-action">
        <div class="approval-icon" aria-hidden="true">✎</div>
        <div>
          <strong>拟执行写操作：导出本地 CSV 报告</strong>
          <p>工具 <code>${esc(approval.tool_name)}</code>。批准后只执行一次；拒绝则不生成文件。文件内容与数据版本绑定，数据变化后旧审批会失效。</p>
        </div>
      </div>
      <div class="approval-grid">
        ${fields || '<div class="approval-field"><span>参数</span><strong>空</strong></div>'}
        <div class="approval-field approval-fields-wide">
          <span>绑定数据版本 · 参数摘要</span>
          <strong>${esc(approval.data_version)} · ${esc(shortHash(approval.args_sha256, 20))}</strong>
        </div>
        <div class="approval-field approval-fields-wide">
          <span>幂等键（决定唯一文件路径，重复提交不会重复写入）</span>
          <strong><code>${esc(shortHash(approval.idempotency_key, 28))}</code></strong>
        </div>
      </div>
      ${readonly
        ? '<div class="approval-readonly-note">只读回放：审批按钮已关闭。请刷新该任务或从当前执行页面处理审批。</div>'
        : `<div class="approval-buttons">
            <button type="button" class="approve-btn" data-decision="approve" ${state.decisionsInFlight ? "disabled" : ""}>批准并导出</button>
            <button type="button" class="reject-btn" data-decision="reject" ${state.decisionsInFlight ? "disabled" : ""}>拒绝，不生成文件</button>
          </div>`}
      <div class="approval-note">审批只绑定此任务、此工具、规范化参数摘要和上述数据版本；不会授权任意文件路径、Shell 或代码执行。</div>`;
    if (!readonly) {
      els.approvalBody.querySelectorAll("[data-decision]").forEach((button) => {
        button.addEventListener("click", () => decideApproval(button.dataset.decision));
      });
    }
  }

  async function decideApproval(decision) {
    const approval = state.pendingApproval;
    if (!approval || state.decisionsInFlight || state.replayMode) return;
    state.decisionsInFlight = true;
    renderApproval();
    try {
      await api(`/api/approvals/${encodeURIComponent(approval.approval_id)}/${decision}`, {
        method: "POST",
      });
      showToast(decision === "approve" ? "已批准。任务正在恢复执行，导出只执行一次。" : "已拒绝。没有生成文件。", "ok");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      state.decisionsInFlight = false;
      await refreshRun();
    }
  }

  function eventKindTone(eventType, payload) {
    if (eventType === "tool_started" || eventType === "tool_attempt_succeeded") return ["tool", "↳"];
    if (eventType === "tool_finished") return payload && payload.ok ? ["tool", "✓"] : ["fail", "×"];
    if (eventType === "tool_attempt_failed" || eventType === "tool_retry_scheduled") return ["fail", "↻"];
    if (eventType === "tool_cancelled") return ["fail", "⊘"];
    if (eventType.startsWith("batch_")) return ["tool", "⇉"];
    if (eventType.startsWith("approval")) return ["approval", "§"];
    if (eventType.startsWith("run_")) {
      if (eventType === "run_started" || eventType === "run_queued") return ["", "▶"];
      if (eventType === "run_succeeded") return ["ok", "✓"];
      if (eventType === "run_failed") return ["fail", "×"];
      return ["approval", "!"];
    }
    if (eventType === "checkpoint_saved") return ["approval", "◆"];
    if (eventType === "context_trimmed") return ["", "≡"];
    return ["model", "•"];
  }

  function describeEvent(event) {
    const p = event.payload || {};
    const type = event.type;
    let title = type;
    let detail = "";
    let tone = "model";
    let icon = "•";
    if (type === "run_queued") {
      title = "任务进入队列"; detail = p.reason ? "审批通过后重新排队" : `模式：${p.mode || "—"}`;
    } else if (type === "run_started") {
      title = "开始执行"; detail = "Runtime 已取得执行权，开始模型回合";
    } else if (type === "model_started") {
      title = `模型第 ${p.call_index || "?"} 次调用`;
      detail = `上下文估算约 ${p.estimated_input_tokens || 0} tokens（估算值，不是账单用量） · 可用工具 ${(p.available_tools || []).length} 个`;
    } else if (type === "model_finished") {
      const names = (p.tool_requests || []).map((item) => item.tool);
      title = names.length ? `模型请求原生工具：${names.join("、")}` : "模型给出最终答复";
      if (p.usage && p.usage.total_tokens) {
        detail = `实际 Token：输入 ${p.usage.input_tokens} / 输出 ${p.usage.output_tokens} / 总计 ${p.usage.total_tokens}`;
      } else {
        detail = "离线脚本模型不产生真实 Token 用量";
      }
    } else if (type === "tool_started") {
      title = `工具 ${p.tool} 开始`; detail = `第 ${p.attempt} 次尝试 · 参数摘要 ${shortHash(p.args_sha256, 16)}`;
    } else if (type === "tool_attempt_succeeded") {
      title = `工具 ${p.tool} 本次尝试成功`; detail = `第 ${p.attempt} 次尝试`;
    } else if (type === "tool_attempt_failed") {
      title = `工具 ${p.tool} 尝试失败`; detail = `第 ${p.attempt} 次 · ${p.error_type || "错误"}${p.will_retry ? " · 将有限重试" : " · 不再重试"}`;
    } else if (type === "tool_retry_scheduled") {
      title = `有限重试：${p.tool}`; detail = `第 ${p.next_attempt} 次将在 ${p.delay_ms} ms 后执行`;
    } else if (type === "tool_finished") {
      if (p.ok) {
        title = `工具 ${p.tool} 执行成功`;
        detail = `共 ${p.attempts} 次尝试${p.duration_ms !== undefined ? ` · ${p.duration_ms} ms` : ""}`;
      } else {
        const message = p.error && p.error.message ? p.error.message : "工具执行失败";
        title = `工具 ${p.tool} 执行失败`;
        detail = `${(p.error && p.error.type) || "错误"}：${message}`;
      }
    } else if (type === "tool_cancelled") {
      title = `工具 ${p.tool} 已取消`; detail = "子任务与并发配额在结束时清理";
    } else if (type === "batch_started") {
      title = "只读批次开始"; detail = `${p.task_count} 个独立只读任务 · 并发上限 ${p.max_concurrency}`;
    } else if (type === "batch_finished") {
      title = "只读批次结束"; detail = `完成 ${p.completed} 项 · 缺失 ${p.missing} 项 · 实际峰值并发 ${p.peak_active}`;
    } else if (type === "checkpoint_saved") {
      title = "检查点已保存"; detail = `版本 v${p.version} · ${p.state_bytes} 字节 · ${p.upstream_version}`;
    } else if (type === "approval_requested") {
      title = `等待人工审批：${p.tool}`; detail = `参数 ${p.args_sha256 ? shortHash(p.args_sha256, 22) : "—"} · 数据版本 ${p.data_version || "—"}`;
    } else if (type === "approval_approved") {
      title = "人工审批通过"; detail = `批准工具 ${p.tool} · 准备恢复检查点`;
    } else if (type === "approval_rejected") {
      title = "人工拒绝写操作"; detail = `工具 ${p.tool} 未执行，不生成文件`;
    } else if (type === "approval_stale") {
      title = "旧审批失效"; detail = "数据版本已经变化，需要重新发起并审批";
    } else if (type === "approval_cancelled") {
      title = "审批已作废"; detail = p.reason || "任务被取消";
    } else if (type === "context_trimmed") {
      title = "上下文按完整轮次裁剪"; detail = `保留 ${p.kept_items}/${p.original_items} 条消息 · 丢弃 ${p.dropped_turns} 个旧轮次 · ${p.kept_chars}/${p.budget_chars} 字符`;
    } else if (type === "run_succeeded") {
      title = "任务执行成功"; detail = `最终回答 ${p.final_answer_chars || 0} 字符`;
    } else if (type === "run_failed") {
      title = `任务失败：${labelReason(p.reason)}`; detail = "失败结果不会展示为成功报告";
    } else if (type === "run_cancelled") {
      title = "任务已取消"; detail = labelReason(p.reason);
    } else if (type === "run_needs_review") {
      title = "任务等待人工核查"; detail = labelReason(p.reason);
    }
    const toneAndIcon = eventKindTone(type, p);
    tone = toneAndIcon[0];
    icon = toneAndIcon[1];
    return { title, detail, tone, icon };
  }

  function renderTimeline() {
    if (!state.events.length) {
      els.timeline.innerHTML = '<div class="timeline-empty">等待运行时写入第一条事件。时间线只展示执行摘要，不包含私有思维链或原始数据行。</div>';
      return;
    }
    const events = [...state.events].sort((a, b) => a.seq - b.seq);
    els.timeline.innerHTML = events.map((event) => {
      const text = describeEvent(event);
      const side = event.duration_ms !== null && event.duration_ms !== undefined
        ? `${event.duration_ms} ms`
        : timeLabel(event.timestamp).split(" ").pop();
      return `<div class="timeline-row">
        <div class="timeline-icon ${esc(text.tone)}">${esc(text.icon)}</div>
        <div class="timeline-copy"><strong>${esc(text.title)}</strong>${text.detail ? `<small>${esc(text.detail)}</small>` : ""}</div>
        <div class="timeline-side">${esc(side)}</div>
      </div>`;
    }).join("");
  }

  function upsertResult(toolCallId, data, eventSeq) {
    if (!data || !data.kind) return;
    const key = toolCallId || `seq-${eventSeq}`;
    const existing = state.results.findIndex((item) => item.key === key);
    const record = { key, data, seq: eventSeq };
    if (existing >= 0) state.results[existing] = record;
    else state.results.push(record);
  }

  function rebuildResultsFromEvents() {
    state.results = [];
    for (const event of [...state.events].sort((a, b) => a.seq - b.seq)) {
      if (event.type === "tool_finished" && event.payload && event.payload.ok && event.payload.data) {
        upsertResult(event.payload.tool_call_id, event.payload.data, event.seq);
      }
    }
  }

  function rowsTable(data, options = {}) {
    const rows = data.rows || [];
    if (!rows.length) {
      return `<div class="empty-result">这个筛选条件没有匹配记录。空结果不会显示为 0 元销售，也不会补造数据。</div>`;
    }
    if (data.kind === "region_summary" || data.kind === "chart") {
      const selected = data.metric;
      return `<div class="table-wrap"><table>
        <thead><tr><th>地区</th><th>已支付金额</th><th>退款金额</th><th>净销售额</th><th>已支付订单数</th></tr></thead>
        <tbody>${rows.map((row) => `<tr>
          <td><strong>${esc(row.region)}</strong></td>
          <td class="num ${selected === "paid_amount" ? "primary-col" : ""}">${esc(row.paid_amount)}</td>
          <td class="num ${selected === "refund_amount" ? "primary-col" : ""}">${esc(row.refund_amount)}</td>
          <td class="num ${selected === "net_sales" ? "primary-col" : ""}">${esc(row.net_sales)}</td>
          <td class="num">${esc(row.order_count)}</td>
        </tr>`).join("")}</tbody>
      </table></div>`;
    }
    if (data.kind === "product_rank") {
      return `<div class="table-wrap"><table>
        <thead><tr><th>排名</th><th>商品</th><th>已支付销量</th><th>净销售额</th></tr></thead>
        <tbody>${rows.map((row) => `<tr>
          <td><span class="rank-badge">${esc(row.rank)}</span></td>
          <td><strong>${esc(row.product_name)}</strong> <code>${esc(row.product_id)}</code></td>
          <td class="num ${data.metric === "quantity" ? "primary-col" : ""}">${esc(row.quantity)} 件</td>
          <td class="num ${data.metric === "net_sales" ? "primary-col" : ""}">${esc(row.net_sales)}</td>
        </tr>`).join("")}</tbody>
      </table></div>`;
    }
    return "";
  }

  function resultTitle(data) {
    if (data.kind === "region_summary") {
      const scope = data.filters && data.filters.region ? data.filters.region : "全部地区";
      return `${scope} · ${labelMetric(data.metric)}汇总`;
    }
    if (data.kind === "chart") {
      const scope = data.filters && data.filters.region ? `${data.filters.region} · ` : "";
      return `${scope}${labelMetric(data.metric)}图表数据`;
    }
    if (data.kind === "product_rank") return `${data.metric === "quantity" ? "已支付商品销量" : "商品净销售额"}排名`;
    if (data.kind === "artifact") return "CSV 报告已生成";
    if (data.kind === "metric_definitions") return "指标口径";
    if (data.kind === "dataset_overview") return "数据结构";
    return "工具结果";
  }

  function resultSubtitle(data) {
    if (data.kind === "region_summary" || data.kind === "chart") {
      const def = (data.definitions || {})[data.metric];
      return def ? def.definition : "固定 SQL 模板、整数分计算";
    }
    if (data.kind === "product_rank") return data.tie_breaker || "所选指标降序排名";
    if (data.kind === "artifact") return data.summary || "写入前已通过人工审批";
    if (data.kind === "metric_definitions") return "来自本地只读 MCP 工具 get_metric_definition";
    if (data.kind === "dataset_overview") return "本地合成 orders 与 refunds，整数分金额";
    return "";
  }

  function makeResultCard(record) {
    const data = record.data;
    const id = `result-${record.key}`;
    if (data.kind === "artifact") {
      return `<section class="result-card artifact-card" id="${esc(id)}">
        <div class="result-head">
          <div><h3>${esc(resultTitle(data))}</h3><p>${esc(resultSubtitle(data))}</p></div>
          <span class="result-tag">写操作 · 已审批</span>
        </div>
        <div class="result-body">
          <div class="artifact-intro">
            <div class="artifact-icon">▤</div>
            <div><strong>报告文件由运行时确定路径并只写一次</strong><p>内容与当前地区汇总来自同一份结果。下载入口仅对已核查的产物开放。</p></div>
          </div>
          <div class="artifact-meta">
            <span>范围 <strong>${esc((data.filters && data.filters.region) || "全部地区")}</strong></span>
            <span>指标 <strong>${esc(labelMetric(data.metric))}</strong></span>
            <span>行数 <strong>${esc(data.row_count)}</strong></span>
            <span>大小 <strong>${esc(data.size_bytes)} 字节</strong></span>
          </div>
          <a class="download-btn" href="/api/runs/${encodeURIComponent(state.runId)}/artifact">下载 CSV 报告 <span aria-hidden="true">↓</span></a>
          <p class="result-foot">确定性路径 <code>${esc(data.path)}</code></p>
          <p class="result-foot">内容 SHA-256 <code>${esc(data.content_sha256)}</code></p>
        </div>
      </section>`;
    }
    if (data.kind === "metric_definitions") {
      const metrics = data.metrics || {};
      return `<section class="result-card" id="${esc(id)}">
        <div class="result-head"><div><h3>${esc(resultTitle(data))}</h3><p>${esc(resultSubtitle(data))}</p></div><span class="result-tag">只读 MCP</span></div>
        <div class="metrics-grid">${Object.entries(metrics).map(([key, value]) => `
          <div class="metric-def"><strong>${esc(value.label || key)} <span class="result-tag">${esc(key)}</span></strong>
          <p>${esc(value.definition || "")}</p><p><code>${esc(value.formula || "")}</code></p></div>`).join("")}</div>
        <p class="result-foot">数据版本 <code>${esc(data.data_version || "—")}</code></p>
      </section>`;
    }
    if (data.kind === "dataset_overview") {
      const counts = data.row_counts || {};
      const statuses = data.order_status_counts || {};
      return `<section class="result-card" id="${esc(id)}">
        <div class="result-head"><div><h3>${esc(resultTitle(data))}</h3><p>${esc(resultSubtitle(data))}</p></div><span class="result-tag">工具观察</span></div>
        <div class="schema-summary">
          <div><strong>orders ${esc(counts.orders || 0)} 行</strong> · refunds ${esc(counts.refunds || 0)} 行 · 已支付订单 ${esc(data.paid_order_count || 0)} 个</div>
          <div>订单状态：${Object.entries(statuses).map(([key, value]) => `${esc(key)} ${esc(value)} 笔`).join(" · ")}</div>
          <div>金额字段均以整数分保存；已支付口径只统计 <code>status = paid</code>，退款先按订单聚合。</div>
          <div>字段与指标完整说明在工具观察中；为避免日志膨胀，本页只显示摘要。</div>
        </div>
        <p class="result-foot">数据版本 <code>${esc(data.data_version || "—")}</code></p>
      </section>`;
    }
    const table = rowsTable(data);
    const metricValue = data.metric;
    return `<section class="result-card" id="${esc(id)}">
      <div class="result-head">
        <div><h3>${esc(resultTitle(data))}</h3><p>${esc(resultSubtitle(data))}</p></div>
        <span class="result-tag">${data.kind === "chart" ? "图表数据结构" : "工具观察"}</span>
      </div>
      ${table}
      <div class="result-foot">数据版本 <code>${esc(data.data_version || "—")}</code> ${metricValue ? ` · 当前指标 <code>${esc(metricValue)}</code>` : ""} ${data.note ? ` · ${esc(data.note)}` : ""}</div>
    </section>`;
  }

  function renderChart() {
    const chartResult = [...state.results].reverse().find((record) => record.data && record.data.kind === "chart");
    if (!chartResult) {
      els.chartCard.hidden = true;
      els.chartCard.classList.remove("has-chart");
      els.chart.innerHTML = "";
      return;
    }
    const data = chartResult.data;
    els.chartCard.hidden = false;
    els.chartCard.classList.add("has-chart");
    if (!window.Plotly) {
      els.chart.innerHTML = '<div class="chart-fallback">本地 Plotly 资源未加载，图表暂不可显示；结果表格仍然可用。</div>';
      return;
    }
    const figure = data.figure || {};
    try {
      window.Plotly.newPlot(
        "chart",
        figure.data || [],
        { ...(figure.layout || {}), autosize: true, height: 330 },
        { displayModeBar: false, responsive: true }
      );
    } catch (error) {
      els.chart.innerHTML = '<div class="chart-fallback">图表渲染失败，表格结果未受影响。</div>';
    }
  }

  function renderResults() {
    if (!state.results.length) {
      els.resultsHost.innerHTML = "";
      renderChart();
      return;
    }
    els.resultsHost.innerHTML = state.results
      .slice()
      .sort((a, b) => (a.seq || 0) - (b.seq || 0))
      .map(makeResultCard)
      .join("");
    renderChart();
  }

  function renderFacts() {
    const run = state.run;
    if (!run) {
      els.runFacts.innerHTML = "";
      return;
    }
    const counts = {};
    let peak = 0;
    let tokens = 0;
    let maxEstimated = 0;
    for (const event of state.events) {
      counts[event.type] = (counts[event.type] || 0) + 1;
      const p = event.payload || {};
      if (event.type === "scheduler_active_changed") peak = Math.max(peak, Number(p.peak) || 0);
      if (event.type === "model_finished" && p.usage && p.usage.total_tokens) tokens += Number(p.usage.total_tokens) || 0;
      if (event.type === "model_started") maxEstimated = Math.max(maxEstimated, Number(p.estimated_input_tokens) || 0);
    }
    let elapsed = "—";
    if (run.created_at && run.finished_at) {
      const ms = new Date(run.finished_at).getTime() - new Date(run.created_at).getTime();
      if (Number.isFinite(ms) && ms >= 0) elapsed = ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
    } else if (run.created_at) {
      elapsed = "进行中";
    }
    const rows = [
      ["状态", STATUS_LABELS[run.status] || run.status],
      ["执行模式", run.mode === "real" ? "真实模型（未验证）" : "离线脚本模型"],
      ["模型调用", `${counts.model_started || 0} 次`],
      ["工具尝试", `${counts.tool_started || 0} 次`],
      ["有限重试", `${counts.tool_retry_scheduled || 0} 次`],
      ["并发峰值", peak ? `${peak}（上限 ${state.config.limits.max_parallel}）` : "—"],
      ["人工审批", `${counts.approval_requested || 0} 次`],
      ["实际 Token", tokens ? String(tokens) : "0（脚本不计费）"],
      ["上下文估算", maxEstimated ? `约 ${maxEstimated} tokens` : "—"],
      ["耗时", elapsed],
    ];
    els.runFacts.innerHTML = rows.map(([key, value]) => `<dt>${esc(key)}</dt><dd>${esc(value)}</dd>`).join("");
    els.dataVersionText.textContent = state.config.data_version;
  }

  // ------------------------------------------------------------- event stream
  function applyEvent(event) {
    if (!event || !event.seq || event.seq <= state.lastSeq) return false;
    state.lastSeq = event.seq;
    state.events.push(event);
    const p = event.payload || {};
    const type = event.type;
    if (!state.run) return true;
    if (type === "run_started") state.run.status = "running";
    else if (type === "run_queued") state.run.status = "queued";
    else if (type === "approval_requested") {
      state.run.status = "waiting_approval";
      state.pendingApproval = {
        approval_id: p.approval_id,
        run_id: state.run.run_id,
        tool_call_id: p.tool_call_id,
        tool_name: p.tool,
        args_preview: p.arguments || {},
        args_sha256: p.args_sha256,
        data_version: p.data_version,
        idempotency_key: p.idempotency_key,
        status: "pending",
      };
    } else if (type === "approval_approved") {
      state.pendingApproval = null;
      if (state.run.status === "waiting_approval") state.run.status = "queued";
    } else if (type === "approval_rejected") {
      state.pendingApproval = null;
      state.run.status = "cancelled";
      state.run.terminal_reason = "approval_rejected";
    } else if (type === "approval_stale") {
      state.pendingApproval = null;
      state.run.status = "needs_review";
      state.run.terminal_reason = "stale_approval";
    } else if (type === "approval_cancelled") {
      state.pendingApproval = null;
    } else if (type === "run_succeeded") {
      state.run.status = "succeeded";
    } else if (type === "run_failed") {
      state.run.status = "failed";
      state.run.terminal_reason = p.reason || state.run.terminal_reason;
    } else if (type === "run_cancelled") {
      state.run.status = "cancelled";
      state.run.terminal_reason = p.reason || state.run.terminal_reason;
      state.pendingApproval = null;
    } else if (type === "run_needs_review") {
      state.run.status = "needs_review";
      state.run.terminal_reason = p.reason || state.run.terminal_reason;
    }
    if (type === "tool_finished" && p.ok && p.data) {
      upsertResult(p.tool_call_id, p.data, event.seq);
    }
    return true;
  }

  async function refreshRun() {
    if (!state.runId) return;
    const runId = state.runId;
    try {
      const bundle = await api(`/api/runs/${encodeURIComponent(runId)}`);
      if (runId !== state.runId) return;
      state.run = bundle.run;
      state.pendingApproval = bundle.pending_approval;
      state.approvals = bundle.approvals || [];
      state.artifacts = bundle.artifacts || [];
      const missed = await api(
        `/api/runs/${encodeURIComponent(runId)}/events?after=${state.lastSeq}`
      );
      if (runId !== state.runId) return;
      let changed = false;
      for (const event of missed.events || []) changed = applyEvent(event) || changed;
      if (changed) rebuildResultsFromEvents();
      if (TERMINAL.has(state.run.status) && state.source) {
        setStreamState("任务终态 · 已读取最终状态", "");
      }
      renderAll();
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  function connectStream(after) {
    closeStream();
    const runId = state.runId;
    if (!runId) return;
    const source = new EventSource(
      `/api/runs/${encodeURIComponent(runId)}/stream?after=${after || 0}`
    );
    state.source = source;
    setStreamState("连接实时事件…", "warn");
    source.onopen = () => setStreamState("实时事件已连接", "live");
    source.onerror = () => {
      if (state.source === source) setStreamState("连接中断，正在从最后序号续读…", "warn");
    };
    source.onmessage = async (message) => {
      if (state.source !== source) return;
      let data;
      try {
        data = JSON.parse(message.data);
      } catch (error) {
        return;
      }
      if (data.type === "stream_end") {
        source.close();
        if (state.source === source) state.source = null;
        setStreamState("实时事件流已结束", "");
        await refreshRun();
        return;
      }
      if (applyEvent(data)) {
        renderAll();
        if (TERMINAL.has((state.run && state.run.status) || "")) {
          // Terminal event may not carry final_answer/error; fetch full run.
          await refreshRun();
        }
      }
    };
  }

  // ------------------------------------------------------------- run actions
  async function submitQuestion(prefill) {
    if (state.loading) return;
    const text = (prefill !== undefined ? prefill : els.input.value).trim();
    if (!text) {
      showToast("请先输入一个销售数据分析问题。", "error");
      els.input.focus();
      return;
    }
    if (state.mode === "real") {
      const real = state.config.modes.find((item) => item.id === "real");
      if (!real || !real.available) {
        showToast(real ? real.note : "真实模型未配置", "error");
        return;
      }
    }
    setBusy(true);
    closeStream();
    try {
      const bundle = await api("/api/runs", {
        method: "POST",
        body: JSON.stringify({
          question: text,
          session_id: state.sessionId || null,
          mode: state.mode,
        }),
      });
      const run = bundle.run;
      state.sessionId = run.session_id;
      state.runId = run.run_id;
      state.run = run;
      state.currentQuestion = text;
      state.pendingApproval = bundle.pending_approval;
      state.approvals = bundle.approvals || [];
      state.artifacts = bundle.artifacts || [];
      state.events = [];
      state.results = [];
      state.lastSeq = 0;
      state.replayMode = false;
      saveLocal();
      showWorkspace();
      clearVisualsForNewRun();
      await refreshRun();
      connectStream(0);
      els.workspace.scrollIntoView({ behavior: "smooth", block: "start" });
      await loadSessions();
      await loadSessionRuns(state.sessionId);
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function openRunSnapshot(runId, options = {}) {
    const readonly = Boolean(options.readonly);
    const connect = Boolean(options.connect);
    closeStream();
    try {
      const snap = await api(`/api/runs/${encodeURIComponent(runId)}/replay`);
      state.runId = snap.run.run_id;
      state.run = snap.run;
      state.sessionId = snap.run.session_id;
      state.currentQuestion = snap.run.question_summary || "历史任务";
      state.events = Array.isArray(snap.events) ? snap.events : [];
      state.lastSeq = state.events.reduce((max, event) => Math.max(max, event.seq || 0), 0);
      state.pendingApproval = snap.pending_approval || null;
      state.approvals = snap.approvals || [];
      state.artifacts = snap.artifacts || [];
      state.replayMode = readonly;
      rebuildResultsFromEvents();
      saveLocal();
      showWorkspace();
      renderAll();
      setStreamState(
        readonly
          ? "只读回放完成 · 未调用模型或工具"
          : TERMINAL.has(snap.run.status)
            ? "任务已结束"
            : "历史已载入，正在连接…",
        readonly ? "" : ""
      );
      if (connect && !TERMINAL.has(snap.run.status)) connectStream(state.lastSeq);
      await loadSessions();
      await loadSessionRuns(snap.run.session_id);
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  async function replayRun(runId) {
    if (!runId) return;
    await openRunSnapshot(runId, { readonly: true, connect: false });
    showToast("只读回放：没有调用模型或工具，也没有写入任何文件。", "ok");
    els.workspace.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function cancelRun() {
    if (!state.runId) return;
    els.cancelBtn.disabled = true;
    try {
      await api(`/api/runs/${encodeURIComponent(state.runId)}/cancel`, { method: "POST" });
      showToast("取消请求已受理。", "ok");
      await refreshRun();
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      els.cancelBtn.disabled = false;
    }
  }

  // ------------------------------------------------------------- init/events
  function bindEvents() {
    els.form.addEventListener("submit", (event) => {
      event.preventDefault();
      submitQuestion();
    });
    els.input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        submitQuestion();
      }
    });
    els.newSession.addEventListener("click", startNewSession);
    els.modeOffline.addEventListener("click", () => chooseMode("offline"));
    els.modeReal.addEventListener("click", () => chooseMode("real"));
    els.refreshBtn.addEventListener("click", () => refreshRun());
    els.replayBtn.addEventListener("click", () => replayRun(state.runId));
    els.cancelBtn.addEventListener("click", cancelRun);
    els.timelineToggle.addEventListener("click", () => {
      const collapsed = els.timeline.classList.toggle("collapsed");
      els.timelineToggle.textContent = collapsed ? "展开" : "收起";
      els.timelineToggle.setAttribute("aria-expanded", String(!collapsed));
    });
  }

  function renderExamples() {
    els.exampleList.innerHTML = EXAMPLES.map((text) =>
      `<button type="button" class="example-btn" data-example="${esc(text)}">${esc(text)}</button>`
    ).join("");
    els.exampleList.querySelectorAll(".example-btn").forEach((button) => {
      button.addEventListener("click", () => {
        els.input.value = button.dataset.example;
        submitQuestion(button.dataset.example);
      });
    });
  }

  async function init() {
    bindEvents();
    renderExamples();
    try {
      state.config = await api("/api/config");
      state.mode = state.config.default_mode === "real" && state.config.modes.find((m) => m.id === "real").available
        ? "real"
        : "offline";
      configureModes();
      await loadSessions();
      const savedSession = loadLocal("miniagent.sessionId");
      const savedRun = loadLocal("miniagent.runId");
      if (savedRun) {
        await openRunSnapshot(savedRun, { readonly: false, connect: true });
      } else if (savedSession) {
        state.sessionId = savedSession;
        renderSessions();
        await loadSessionRuns(savedSession);
      }
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  window.addEventListener("DOMContentLoaded", init);
  window.addEventListener("beforeunload", closeStream);
})();
