"""The reusable MiniAgent runtime, built on the OpenAI Agents SDK public APIs."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import os
import time
import uuid
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any, AsyncIterator, Awaitable, Callable

from agents import (
    Agent,
    FunctionTool,
    Model,
    ModelResponse,
    ModelSettings,
    RunConfig,
    Runner,
    RunState,
    SQLiteSession,
    set_tracing_disabled,
)
from agents.exceptions import MaxTurnsExceeded
from agents.lifecycle import RunHooksBase
from agents.run_config import ModelInputData
from agents.usage import Usage
from pydantic import ValidationError

from .context import BudgetingInputFilter
from .errors import (
    ApprovalConflictError,
    DuplicateNoProgressError,
    ModelConfigurationError,
    RunTransitionError,
)
from .models import (
    ApprovalClaim,
    ApprovalRecord,
    ApprovalStatus,
    RunRecord,
    RunStatus,
    ToolError,
    ToolOutcome,
)
from .registry import (
    ToolCallContext,
    ToolDescriptor,
    ToolRegistry,
    canonical_arguments,
)
from .scheduler import BatchRequest, ToolScheduler
from .store import Store


ModelFactory = Callable[[str, str], Model]
DataVersionGetter = Callable[[], str]
Authorizer = Callable[[ToolDescriptor, Any], bool | Awaitable[bool]]


@dataclass
class RuntimeSettings:
    max_turns: int = 10
    total_timeout_seconds: float = 60.0
    duplicate_threshold: int = 2
    max_parallel: int = 2
    context_char_budget: int = 18000
    max_output_chars: int = 12000
    max_final_answer_chars: int = 16000
    # Optional per-model-response cap (used for conservative real-model tests).
    max_output_tokens: int | None = None

    def validate(self) -> None:
        if self.max_turns < 1:
            raise ValueError("max_turns 必须 >= 1")
        if self.total_timeout_seconds <= 0:
            raise ValueError("total_timeout_seconds 必须 > 0")
        if self.duplicate_threshold < 1:
            raise ValueError("duplicate_threshold 必须 >= 1")
        if self.max_parallel < 1:
            raise ValueError("max_parallel 必须 >= 1")
        if self.context_char_budget < 1:
            raise ValueError("context_char_budget 必须 >= 1")
        if self.max_output_tokens is not None and self.max_output_tokens < 1:
            raise ValueError("max_output_tokens 必须 >= 1 或省略")


@dataclass
class _RunTracker:
    model_calls: int = 0
    estimated_input_chars: int = 0
    estimated_input_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_requests: int = 0
    model_started: float | None = None
    last_request_key: str | None = None
    repeated_count: int = 0
    failed_required: set[str] = field(default_factory=set)
    unknown_tools: set[str] = field(default_factory=set)
    uncertain: bool = False
    review_reason: str | None = None
    tool_calls: int = 0

    def note_model_request(self, name: str, raw_arguments: str, threshold: int) -> None:
        _canonical, digest = canonical_arguments(raw_arguments)
        key = f"{name}:{digest}"
        if key == self.last_request_key:
            self.repeated_count += 1
        else:
            self.last_request_key = key
            self.repeated_count = 1
        if self.repeated_count > threshold:
            raise DuplicateNoProgressError(name, digest, self.repeated_count)

    def usage_payload(self) -> dict[str, int]:
        return {
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "total_tokens": self.total_tokens,
            "requests": self.total_requests,
        }


class GuardedModel(Model):
    """Public Model wrapper that stops repeated identical tool requests."""

    def __init__(
        self,
        inner: Model,
        *,
        guard: Callable[[ModelResponse], None],
    ) -> None:
        self.inner = inner
        self.guard = guard

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        response = await self.inner.get_response(*args, **kwargs)
        self.guard(response)
        return response

    async def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for event in self.inner.stream_response(*args, **kwargs):
            yield event

    async def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result

    def get_retry_advice(self, request: Any) -> Any:
        getter = getattr(self.inner, "get_retry_advice", None)
        return getter(request) if getter is not None else None


class RuntimeHooks(RunHooksBase):
    """Turns SDK lifecycle callbacks into safe, structured execution events."""

    def __init__(self, runtime: "AgentRuntime", run_id: str, tracker: _RunTracker) -> None:
        self.runtime = runtime
        self.run_id = run_id
        self.tracker = tracker

    async def on_llm_start(
        self,
        context: Any,
        agent: Agent[Any],
        system_prompt: str | None,
        input_items: list[Any],
    ) -> None:
        tracker = self.tracker
        tracker.model_calls += 1
        tracker.model_started = time.perf_counter()
        encoded = json.dumps(input_items, ensure_ascii=False, default=str)
        tracker.estimated_input_chars = len(encoded)
        tracker.estimated_input_tokens = math.ceil(len(encoded) / 4)
        self.runtime._emit(
            self.run_id,
            "model_started",
            {
                "call_index": tracker.model_calls,
                "estimated_input_tokens": tracker.estimated_input_tokens,
                "input_item_count": len(input_items),
                "available_tools": [getattr(tool, "name", "?") for tool in agent.tools],
            },
        )

    async def on_llm_end(
        self,
        context: Any,
        agent: Agent[Any],
        response: ModelResponse,
    ) -> None:
        tracker = self.tracker
        duration_ms = (
            int((time.perf_counter() - tracker.model_started) * 1000)
            if tracker.model_started is not None
            else 0
        )
        usage: Usage | None = getattr(response, "usage", None)
        if usage is not None:
            tracker.total_input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
            tracker.total_output_tokens += int(getattr(usage, "output_tokens", 0) or 0)
            tracker.total_tokens += int(getattr(usage, "total_tokens", 0) or 0)
            tracker.total_requests += int(getattr(usage, "requests", 0) or 0)
        output = list(getattr(response, "output", []) or [])
        tool_requests: list[dict[str, Any]] = []
        output_types: list[str] = []
        for item in output:
            item_type = getattr(item, "type", None)
            output_types.append(str(item_type))
            if item_type == "function_call":
                tool_requests.append(
                    {
                        "tool": getattr(item, "name", None),
                        "tool_call_id": getattr(item, "call_id", None),
                    }
                )
        self.runtime._emit(
            self.run_id,
            "model_finished",
            {
                "call_index": tracker.model_calls,
                "duration_ms": duration_ms,
                "usage": {
                    "input_tokens": int(getattr(usage, "input_tokens", 0) or 0) if usage else 0,
                    "output_tokens": int(getattr(usage, "output_tokens", 0) or 0) if usage else 0,
                    "total_tokens": int(getattr(usage, "total_tokens", 0) or 0) if usage else 0,
                    "requests": int(getattr(usage, "requests", 0) or 0) if usage else 0,
                },
                "tool_requests": tool_requests,
                "output_types": output_types,
            },
            duration_ms=duration_ms,
        )


class AgentRuntime:
    """Reusable execution layer.

    Business state is authoritative in :class:`Store`. Conversation records are
    authoritative in the SDK's ``SQLiteSession`` tables; the runtime never
    duplicates message bodies into its own event tables.
    """

    def __init__(
        self,
        *,
        store: Store,
        registry: ToolRegistry,
        model_factory: ModelFactory,
        instructions: str,
        settings: RuntimeSettings | None = None,
        data_version_getter: DataVersionGetter | None = None,
        authorizer: Authorizer | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.model_factory = model_factory
        self.instructions = instructions
        self.settings = settings or RuntimeSettings()
        self.settings.validate()
        self.data_version_getter = data_version_getter or (lambda: "unversioned-v1")
        self.authorizer = authorizer
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._trackers: dict[str, _RunTracker] = {}
        try:
            self.upstream_version = f"openai-agents:{version('openai-agents')}"
        except PackageNotFoundError:
            self.upstream_version = "openai-agents:unknown"
        set_tracing_disabled(True)

    # ------------------------------------------------------------------ events
    def _emit(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
    ) -> None:
        self.store.append_event(
            run_id, event_type, payload, duration_ms=duration_ms
        )

    # ------------------------------------------------------------ public API
    async def create_run(
        self,
        question: str,
        *,
        session_id: str | None = None,
        mode: str = "offline",
        start: bool = True,
    ) -> RunRecord:
        cleaned = " ".join(question.split())
        if not cleaned:
            raise ValueError("问题不能为空")
        if mode not in {"offline", "real"}:
            raise ValueError("mode 必须是 offline 或 real")
        session_id = session_id or f"sess-{uuid.uuid4().hex}"
        run_id = f"run-{uuid.uuid4().hex}"
        # Only a bounded summary enters event logs; the full question stays in
        # the verified SDK SQLite session history, not in our event store.
        summary = cleaned[:36] + ("…" if len(cleaned) > 36 else "")
        self.store.create_run(
            run_id=run_id,
            session_id=session_id,
            mode=mode,
            question_summary=summary,
            session_title=summary[:40],
        )
        if start:
            self._spawn(self._execute(run_id, question=cleaned), run_id)
        record = self.store.get_run(run_id)
        assert record is not None
        return record

    async def run_now(
        self,
        question: str,
        *,
        session_id: str | None = None,
        mode: str = "offline",
        timeout: float | None = None,
    ) -> RunRecord:
        record = await self.create_run(question, session_id=session_id, mode=mode)
        return await self.wait_for_run(record.run_id, timeout=timeout)

    def _spawn(self, coro: Awaitable[Any], run_id: str) -> asyncio.Task[Any]:
        existing = self._tasks.get(run_id)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(coro, name=f"miniagent:{run_id}")
        self._tasks[run_id] = task

        def cleanup(finished: asyncio.Task[Any]) -> None:
            if self._tasks.get(run_id) is finished:
                self._tasks.pop(run_id, None)
            # Retrieve any exception so a failed background task is never an
            # "exception was never retrieved" surprise. _execute records state.
            if not finished.cancelled():
                try:
                    finished.exception()
                except BaseException:
                    pass

        task.add_done_callback(cleanup)
        return task

    async def wait_for_run(
        self, run_id: str, *, timeout: float | None = None, stop_on_approval: bool = True
    ) -> RunRecord:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            record = self.store.get_run(run_id)
            if record is None:
                raise KeyError(run_id)
            if record.status in {
                RunStatus.succeeded,
                RunStatus.failed,
                RunStatus.cancelled,
                RunStatus.needs_review,
            }:
                return record
            if stop_on_approval and record.status == RunStatus.waiting_approval:
                return record
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError(f"等待任务超时：{run_id}")
            task = self._tasks.get(run_id)
            if task is not None and task.done():
                # A done task must have written a terminal/waiting state. Await
                # it once so an opt-in debug exception is not hidden, then
                # verify the persisted state rather than trusting dispatch.
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                record = self.store.get_run(run_id)
                if record is not None and (
                    record.status.value in {"succeeded", "failed", "cancelled", "needs_review"}
                    or (stop_on_approval and record.status == RunStatus.waiting_approval)
                ):
                    return record
                raise RuntimeError("执行任务已结束，但没有写入可观察的终态或审批等待状态")
            await asyncio.sleep(0.01)

    async def cancel_run(self, run_id: str) -> RunRecord:
        record = self.store.get_run(run_id)
        if record is None:
            raise KeyError(run_id)
        if record.status.value in {
            RunStatus.succeeded.value,
            RunStatus.failed.value,
            RunStatus.cancelled.value,
            RunStatus.needs_review.value,
        }:
            return record
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            result = self.store.get_run(run_id)
            assert result is not None
            return result
        # No executor in this process. waiting_approval/queued can be cancelled
        # directly; a running row without a task needs review instead of an
        # unsafe instruction-level resume.
        if record.status in {RunStatus.waiting_approval, RunStatus.queued}:
            self.store.cancel_waiting_or_queued(run_id, "cancelled_by_user")
        elif record.status == RunStatus.running:
            self.store.transition(
                run_id,
                RunStatus.needs_review,
                allowed_from={RunStatus.running},
                terminal_reason="orphaned_running_task",
                event_type="run_needs_review",
                event_payload={"reason": "orphaned_running_task"},
            )
        result = self.store.get_run(run_id)
        assert result is not None
        return result

    async def decide_approval(
        self, approval_id: str, decision: str, *, decided_by: str = "local_user"
    ) -> ApprovalClaim:
        """Atomically approve/reject; resumes exactly one executor for approval."""
        try:
            claim = self.store.claim_approval(
                approval_id,
                decision,
                current_data_version=self._current_data_version(),
                decided_by=decided_by,
            )
        except ApprovalConflictError:
            raise
        if claim.outcome == "approved":
            self._spawn(self._execute(claim.run_id, resume=True), claim.run_id)
        return claim

    def get_run_bundle(self, run_id: str) -> dict[str, Any]:
        record = self.store.get_run(run_id)
        if record is None:
            raise KeyError(run_id)
        approvals = self.store.list_approvals(run_id)
        artifacts = self.store.list_artifacts(run_id)
        return {
            "run": record.model_dump(mode="json"),
            "approvals": [item.model_dump(mode="json") for item in approvals],
            "pending_approval": next(
                (
                    item.model_dump(mode="json")
                    for item in approvals
                    if item.status == ApprovalStatus.pending
                ),
                None,
            ),
            "artifacts": [item.model_dump(mode="json") for item in artifacts],
        }

    def recover_interrupted_runs(self) -> int:
        return self.store.recover_interrupted_runs()

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # ----------------------------------------------------------- model factory
    def _current_data_version(self) -> str:
        try:
            return str(self.data_version_getter())
        except Exception:
            return "version-unavailable"

    # --------------------------------------------------------------- execution
    async def _execute(
        self,
        run_id: str,
        *,
        resume: bool = False,
        question: str | None = None,
    ) -> None:
        tracker = _RunTracker()
        self._trackers[run_id] = tracker
        session: SQLiteSession | None = None
        try:
            if not self.store.claim_run_for_execution(run_id):
                return
            record = self.store.get_run(run_id)
            if record is None:
                return
            session = SQLiteSession(record.session_id, self.store.db_path)
            scheduler = ToolScheduler(
                self.registry,
                emit=lambda event_type, payload: self._emit(run_id, event_type, payload),
                authorizer=self.authorizer,
                max_concurrency=self.settings.max_parallel,
                max_output_chars=self.settings.max_output_chars,
            )
            serial_lock = asyncio.Lock()
            context_filter = BudgetingInputFilter(
                self.settings.context_char_budget,
                on_report=lambda report: self._emit(run_id, "context_trimmed", report),
            )

            def context_report(report: dict[str, Any]) -> None:
                tracker.estimated_input_chars = report["kept_chars"]
                tracker.estimated_input_tokens = math.ceil(report["kept_chars"] / 4)
                self._emit(run_id, "context_trimmed", report)

            context_filter.on_report = context_report
            model = GuardedModel(
                self.model_factory(record.mode, run_id),
                guard=self._make_guards(run_id, tracker),
            )
            agent = Agent(
                name="MiniAgent",
                instructions=self.instructions,
                tools=self._build_sdk_tools(run_id, scheduler, serial_lock),
                model=model,
                model_settings=ModelSettings(
                    max_tokens=self.settings.max_output_tokens
                ),
            )
            hooks = RuntimeHooks(self, run_id, tracker)
            config = RunConfig(
                tracing_disabled=True,
                trace_include_sensitive_data=False,
                call_model_input_filter=context_filter,
                workflow_name="MiniAgent",
                tool_not_found_behavior="return_error_to_model",
            )
            if resume:
                checkpoint = self.store.load_checkpoint(run_id)
                if checkpoint is None:
                    self._transition_review(run_id, "checkpoint_missing")
                    return
                restored = await RunState.from_string(agent, checkpoint["state_json"])
                interruptions = restored.get_interruptions()
                if not interruptions:
                    self._transition_review(run_id, "checkpoint_has_no_interruption")
                    return
                approved = {
                    item.tool_call_id: item
                    for item in self.store.list_approvals(run_id)
                    if item.status == ApprovalStatus.approved
                }
                for item in interruptions:
                    tool_name, tool_call_id, raw_args = self._interruption_fields(item)
                    approval = approved.get(tool_call_id)
                    if approval is None:
                        self._transition_review(run_id, "approval_missing")
                        return
                    args_json, args_sha = canonical_arguments(raw_args)
                    if (
                        approval.tool_name != tool_name
                        or approval.args_sha256 != args_sha
                        or approval.args_json != args_json
                    ):
                        self._transition_review(run_id, "approval_binding_mismatch")
                        return
                    if approval.data_version != self._current_data_version():
                        self._transition_review(run_id, "stale_approval")
                        return
                    restored.approve(item)
                result = await asyncio.wait_for(
                    Runner.run(
                        agent,
                        restored,
                        max_turns=self.settings.max_turns,
                        hooks=hooks,
                        run_config=config,
                        session=session,
                    ),
                    timeout=self.settings.total_timeout_seconds,
                )
            else:
                if question is None:
                    self._fail_run(
                        run_id,
                        "internal_error",
                        {"type": "internal_error", "message": "缺少本轮问题输入"},
                    )
                    return
                result = await asyncio.wait_for(
                    Runner.run(
                        agent,
                        question,
                        max_turns=self.settings.max_turns,
                        hooks=hooks,
                        run_config=config,
                        session=session,
                    ),
                    timeout=self.settings.total_timeout_seconds,
                )
            self._handle_result(run_id, result, tracker)
        except asyncio.CancelledError:
            self.store.transition(
                run_id,
                RunStatus.cancelled,
                allowed_from={RunStatus.running},
                terminal_reason="cancelled_by_user",
                event_type="run_cancelled",
                event_payload={"reason": "cancelled_by_user"},
            )
        except MaxTurnsExceeded:
            self._fail_run(
                run_id,
                "max_turns_exceeded",
                {"type": "max_turns_exceeded", "message": "达到最大模型轮次"},
            )
        except DuplicateNoProgressError as exc:
            self._fail_run(
                run_id,
                "duplicate_no_progress",
                {
                    "type": "duplicate_no_progress",
                    "message": str(exc),
                    "tool": exc.tool_name,
                    "count": exc.count,
                },
            )
        except TimeoutError:
            self._fail_run(
                run_id,
                "deadline_exceeded",
                {"type": "deadline_exceeded", "message": "任务超过总时限"},
            )
        except ModelConfigurationError as exc:
            self._fail_run(
                run_id,
                "model_configuration_error",
                {"type": "model_configuration_error", "message": str(exc)[:300]},
            )
        except Exception as exc:  # never expose secrets or raw provider payloads
            if os.environ.get("MINIAGENT_DEBUG") == "1":
                raise
            if isinstance(exc, RunTransitionError):
                return
            self._fail_run(
                run_id,
                "model_error" if exc.__class__.__module__.startswith("agents.") else "internal_error",
                {
                    "type": exc.__class__.__name__,
                    "message": "执行过程中发生错误，详细信息未写入事件日志",
                },
            )
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            self._trackers.pop(run_id, None)

    def _make_guards(
        self, run_id: str, tracker: _RunTracker
    ) -> Callable[[ModelResponse], None]:
        def guard(response: ModelResponse) -> None:
            for item in response.output:
                if getattr(item, "type", None) != "function_call":
                    continue
                name = str(getattr(item, "name", ""))
                raw_args = getattr(item, "arguments", "{}")
                if name != "analyze_batch" and self.registry.get(name) is None:
                    tracker.unknown_tools.add(name)
                    self._emit(
                        run_id,
                        "model_tool_rejected",
                        {
                            "tool": name,
                            "tool_call_id": getattr(item, "call_id", None),
                            "error_type": "unknown_tool",
                            "message": "模型请求了未注册的工具；错误已回传给模型",
                        },
                    )
                    continue
                tracker.note_model_request(
                    name, raw_args, self.settings.duplicate_threshold
                )

        return guard

    def _build_sdk_tools(
        self,
        run_id: str,
        scheduler: ToolScheduler,
        serial_lock: asyncio.Lock,
    ) -> list[FunctionTool]:
        result: list[FunctionTool] = []
        for spec in self.registry.list():
            def make_callback(tool_name: str):
                async def on_invoke(ctx: Any, args_json: str) -> str:
                    return await self._invoke_tool(
                        run_id,
                        tool_name,
                        getattr(ctx, "tool_call_id", "unknown"),
                        args_json,
                        scheduler,
                        serial_lock,
                    )

                return on_invoke

            result.append(
                FunctionTool(
                    name=spec.name,
                    description=spec.description,
                    params_json_schema=spec.json_schema(),
                    on_invoke_tool=make_callback(spec.name),
                    strict_json_schema=False,
                    needs_approval=bool(spec.policy.needs_approval),
                )
            )

        async def invoke_batch(ctx: Any, args_json: str) -> str:
            return await self._invoke_batch(
                run_id,
                getattr(ctx, "tool_call_id", "unknown"),
                args_json,
                scheduler,
                serial_lock,
            )

        result.append(
            FunctionTool(
                name="analyze_batch",
                description=(
                    "并行执行一组彼此独立、只读且已声明可并发的分析任务。"
                    "适用：比较多个地区或多个维度的只读汇总；不要放入导出、写入或相互依赖的步骤。"
                    "每个任务由 tool 和 arguments 组成，结果按输入顺序返回。"
                ),
                params_json_schema=BatchRequest.model_json_schema(),
                on_invoke_tool=invoke_batch,
                strict_json_schema=False,
                needs_approval=False,
            )
        )
        return result

    async def _invoke_tool(
        self,
        run_id: str,
        tool_name: str,
        tool_call_id: str,
        args_json: str,
        scheduler: ToolScheduler,
        serial_lock: asyncio.Lock,
    ) -> str:
        tracker = self._trackers[run_id]
        spec = self.registry.get(tool_name)
        async with serial_lock:
            if spec is None:
                outcome = await scheduler.execute(
                    tool_name,
                    args_json,
                    context=ToolCallContext(run_id=run_id, tool_call_id=tool_call_id),
                )
                return outcome.model_dump_json()
            args = spec.args_model
            raw: Any = {}
            try:
                raw = json.loads(args_json) if args_json.strip() else {}
            except (json.JSONDecodeError, TypeError):
                raw = args_json
            canonical_text, args_sha = canonical_arguments(args_json)
            idempotency_key = hashlib.sha256(
                f"{run_id}|{tool_call_id}|{args_sha}|{self._current_data_version()}".encode(
                    "utf-8"
                )
            ).hexdigest()
            if spec.policy.needs_approval or not spec.policy.read_only:
                approval = self.store.get_approval_for_call(run_id, tool_call_id)
                if (
                    approval is None
                    or approval.status != ApprovalStatus.approved
                    or approval.tool_name != tool_name
                    or approval.args_sha256 != args_sha
                    or approval.args_json != canonical_text
                ):
                    outcome = self._guard_outcome(
                        tool_name,
                        tool_call_id,
                        "permission_denied",
                        "没有与本次工具调用绑定的有效审批",
                    )
                    tracker.review_reason = "approval_binding_mismatch"
                    tracker.uncertain = True
                    self._emit(run_id, "tool_finished", _outcome_event_payload(outcome))
                    self._observe_outcome(run_id, outcome)
                    return outcome.model_dump_json()
                if approval.data_version != self._current_data_version():
                    outcome = self._guard_outcome(
                        tool_name,
                        tool_call_id,
                        "uncertain_write",
                        "审批绑定的数据版本已变化，拒绝写入",
                    )
                    tracker.review_reason = "stale_approval"
                    tracker.uncertain = True
                    self._emit(run_id, "tool_finished", _outcome_event_payload(outcome))
                    self._observe_outcome(run_id, outcome)
                    return outcome.model_dump_json()
                idempotency_key = approval.idempotency_key
            outcome = await scheduler.execute(
                tool_name,
                args_json,
                context=ToolCallContext(
                    run_id=run_id,
                    tool_call_id=tool_call_id,
                    idempotency_key=idempotency_key,
                ),
            )
            self._observe_outcome(run_id, outcome)
            return outcome.model_dump_json()

    def _guard_outcome(
        self, tool_name: str, tool_call_id: str, error_type: str, message: str
    ) -> ToolOutcome:
        return ToolOutcome(
            ok=False,
            tool=tool_name,
            tool_call_id=tool_call_id,
            error=ToolError(type=error_type, message=message),
            attempts=0,
        )

    async def _invoke_batch(
        self,
        run_id: str,
        parent_call_id: str,
        args_json: str,
        scheduler: ToolScheduler,
        serial_lock: asyncio.Lock,
    ) -> str:
        tracker = self._trackers[run_id]
        async with serial_lock:
            try:
                request = BatchRequest.model_validate_json(args_json)
            except (ValidationError, ValueError) as exc:
                outcome = self._guard_outcome(
                    "analyze_batch", parent_call_id, "invalid_arguments", "批量请求参数无效"
                )
                outcome.error.details = {
                    "exception_type": type(exc).__name__,
                }
                self._emit(run_id, "tool_finished", _outcome_event_payload(outcome))
                self._observe_outcome(run_id, outcome)
                return outcome.model_dump_json()
            self._emit(
                run_id,
                "batch_started",
                {
                    "tool": "analyze_batch",
                    "tool_call_id": parent_call_id,
                    "task_count": len(request.tasks),
                    "max_concurrency": scheduler.max_concurrency,
                },
            )
            try:
                data = await scheduler.execute_batch(
                    request,
                    context=ToolCallContext(run_id=run_id, tool_call_id=parent_call_id),
                )
            except asyncio.CancelledError:
                raise
            except ValueError as exc:
                outcome = self._guard_outcome(
                    "analyze_batch", parent_call_id, "invalid_arguments", "批量任务未通过准入检查"
                )
                outcome.error.details = {"errors": str(exc)[:1500]}
                self._observe_outcome(run_id, outcome)
                self._emit(run_id, "batch_finished", {"tool_call_id": parent_call_id, "ok": False})
                return outcome.model_dump_json()
            except Exception as exc:
                outcome = self._guard_outcome(
                    "analyze_batch", parent_call_id, "permanent_error", "批量调度失败"
                )
                outcome.error.details = {"exception_type": type(exc).__name__}
                self._observe_outcome(run_id, outcome)
                self._emit(run_id, "batch_finished", {"tool_call_id": parent_call_id, "ok": False})
                return outcome.model_dump_json()

            sub_outcomes = [
                ToolOutcome.model_validate(item) for item in data.get("results", [])
            ]
            for sub_outcome in sub_outcomes:
                self._observe_outcome(run_id, sub_outcome)
            parent_ok = all(item.ok for item in sub_outcomes)
            outcome = ToolOutcome(
                ok=parent_ok,
                tool="analyze_batch",
                tool_call_id=parent_call_id,
                data=data,
                error=None
                if parent_ok
                else ToolError(
                    type="batch_partial_failure",
                    message="批量任务中有失败项，已完成结果仍保留在各 results 中",
                ),
                attempts=1,
                duration_ms=sum(item.duration_ms for item in sub_outcomes),
            )
            self._observe_outcome(run_id, outcome)
            self._emit(
                run_id,
                "batch_finished",
                {
                    "tool_call_id": parent_call_id,
                    "ok": parent_ok,
                    "completed": sum(1 for item in sub_outcomes if item.ok),
                    "missing": sum(1 for item in sub_outcomes if not item.ok),
                    "peak_active": data.get("peak_active"),
                },
            )
            return outcome.model_dump_json()

    def _observe_outcome(self, run_id: str, outcome: ToolOutcome) -> None:
        tracker = self._trackers.get(run_id)
        if tracker is None:
            return
        tracker.tool_calls += 1
        if outcome.ok:
            tracker.failed_required.discard(outcome.tool)
            # A successful, registered tool after an unknown-tool rejection is
            # observable progress; otherwise the unknown failure stays blocking.
            tracker.unknown_tools.clear()
            return
        if outcome.error and outcome.error.type == "uncertain_write":
            tracker.uncertain = True
            tracker.review_reason = tracker.review_reason or "uncertain_write"
        spec = self.registry.get(outcome.tool)
        required = spec.policy.required if spec is not None else True
        if required and not tracker.uncertain:
            tracker.failed_required.add(outcome.tool)
        elif required and outcome.error and outcome.error.type != "uncertain_write":
            tracker.failed_required.add(outcome.tool)

    # ----------------------------------------------------------- result paths
    @staticmethod
    def _interruption_fields(item: Any) -> tuple[str, str, str]:
        raw = getattr(item, "raw_item", item)
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump(mode="json")
        if not isinstance(raw, dict):
            raw = dict(raw) if hasattr(raw, "items") else {}
        tool_name = str(getattr(item, "tool_name", None) or raw.get("name") or "")
        tool_call_id = str(raw.get("call_id") or raw.get("id") or "")
        raw_args = raw.get("arguments", "{}")
        if not isinstance(raw_args, str):
            raw_args = json.dumps(raw_args, ensure_ascii=False)
        return tool_name, tool_call_id, raw_args

    @staticmethod
    def _preview_args(args_json: str) -> dict[str, Any]:
        try:
            parsed = json.loads(args_json)
        except (json.JSONDecodeError, TypeError):
            return {"_raw": args_json[:300]}
        if not isinstance(parsed, dict):
            return {"_value": parsed}
        if len(args_json) <= 1500:
            return parsed
        return {
            "_truncated": True,
            "preview": args_json[:400],
            "keys": sorted(parsed),
        }

    def _transition_review(self, run_id: str, reason: str) -> bool:
        return self.store.transition(
            run_id,
            RunStatus.needs_review,
            allowed_from={RunStatus.running},
            terminal_reason=reason,
            error={"type": "needs_review", "reason": reason},
            event_type="run_needs_review",
            event_payload={"reason": reason},
        )

    def _fail_run(
        self, run_id: str, reason: str, error: dict[str, Any]
    ) -> bool:
        return self.store.transition(
            run_id,
            RunStatus.failed,
            allowed_from={RunStatus.running},
            terminal_reason=reason,
            error=error,
            event_type="run_failed",
            event_payload={"reason": reason},
        )

    def _handle_result(
        self,
        run_id: str,
        result: Any,
        tracker: _RunTracker,
    ) -> None:
        interruptions = list(getattr(result, "interruptions", []) or [])
        if interruptions:
            if len(interruptions) > 1:
                # v0.1 deliberately supports one pending write per checkpoint.
                # Saving the checkpoint allows an operator to inspect the exact
                # state; we refuse to silently resume a multi-approval shape.
                try:
                    state_json = result.to_state().to_string()
                    self.store.save_checkpoint(
                        run_id, state_json, self.upstream_version
                    )
                except Exception:
                    pass
                self._transition_review(run_id, "multiple_approvals_unsupported")
                return
            item = interruptions[0]
            tool_name, tool_call_id, raw_args = self._interruption_fields(item)
            spec = self.registry.get(tool_name)
            if spec is None:
                self._fail_run(
                    run_id,
                    "unknown_tool",
                    {"type": "unknown_tool", "message": f"审批请求引用了未注册工具：{tool_name}"},
                )
                return
            args_json, args_sha = canonical_arguments(raw_args)
            approval_id = f"apr-{uuid.uuid4().hex}"
            data_version = self._current_data_version()
            idempotency_key = hashlib.sha256(
                f"{run_id}|{tool_call_id}|{args_sha}|{data_version}".encode("utf-8")
            ).hexdigest()
            try:
                state_json = result.to_state().to_string()
            except Exception:
                self._transition_review(run_id, "checkpoint_serialization_failed")
                return
            self.store.suspend_for_approval(
                run_id=run_id,
                state_json=state_json,
                upstream_version=self.upstream_version,
                approval_id=approval_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                args_sha256=args_sha,
                args_json=args_json,
                args_preview=self._preview_args(args_json),
                data_version=data_version,
                idempotency_key=idempotency_key,
            )
            return

        # No interruption: choose a truthful terminal state. The SDK's text
        # output cannot override an unresolved required tool failure.
        final_answer = self._stringify_final(result.final_output)
        if tracker.uncertain:
            self._transition_review(run_id, tracker.review_reason or "uncertain_write")
            return
        if tracker.failed_required or tracker.unknown_tools:
            tools = sorted(tracker.failed_required) + [
                f"unknown:{name}" for name in sorted(tracker.unknown_tools)
            ]
            self.store.transition(
                run_id,
                RunStatus.failed,
                allowed_from={RunStatus.running},
                terminal_reason="required_tool_failed",
                error={
                    "type": "required_tool_failed",
                    "tools": tools,
                    "message": "必需工具失败，不能展示成功结果",
                },
                event_type="run_failed",
                event_payload={"reason": "required_tool_failed", "tools": tools},
            )
            return
        if len(final_answer) > self.settings.max_final_answer_chars:
            final_answer = final_answer[: self.settings.max_final_answer_chars] + "…"
        self.store.transition(
            run_id,
            RunStatus.succeeded,
            allowed_from={RunStatus.running},
            terminal_reason=None,
            event_type="run_succeeded",
            event_payload={
                "model_calls": tracker.model_calls,
                "tool_calls": tracker.tool_calls,
                "usage": tracker.usage_payload(),
                "final_answer_chars": len(final_answer),
            },
            final_answer=final_answer,
        )

    @staticmethod
    def _stringify_final(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            return str(value)


def _outcome_event_payload(outcome: ToolOutcome) -> dict[str, Any]:
    return outcome.model_dump(mode="json")
