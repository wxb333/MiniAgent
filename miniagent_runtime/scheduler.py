"""Bounded concurrency, validation, timeout, cancellation, and retry policy."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field

from .errors import (
    OutputBudgetExceeded,
    PermissionDeniedError,
    ToolExecutionError,
    TransientToolError,
    UncertainWriteError,
)
from .models import ToolError, ToolOutcome
from .registry import ToolCallContext, ToolDescriptor, ToolRegistry, canonical_arguments

Authorizer = Callable[[ToolDescriptor, BaseModel], bool | Awaitable[bool]]
EventEmitter = Callable[[str, dict[str, Any]], None]


class BatchTask(BaseModel):
    tool: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class BatchRequest(BaseModel):
    tasks: list[BatchTask] = Field(min_length=1, max_length=8)


def build_batch_args_model() -> type[BaseModel]:
    return BatchRequest


class ToolScheduler:
    """Executes one tool call with a conservative, explicit policy.

    Concurrency is only used by :meth:`execute_batch`, and every task in that
    batch must be declared read-only *and* concurrency-safe. Normal calls are
    serialized by the runtime. Retries happen only here, never at the SDK tool
    boundary or for a write.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        emit: EventEmitter | None = None,
        authorizer: Authorizer | None = None,
        max_concurrency: int = 2,
        max_output_chars: int = 12000,
        backoff_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency 必须 >= 1")
        self.registry = registry
        self.emit = emit or (lambda _type, _payload: None)
        self.authorizer = authorizer
        self.max_concurrency = max_concurrency
        self.max_output_chars = max_output_chars
        self.backoff_sleep = backoff_sleep
        self._active = 0
        self.peak_active = 0

    @property
    def active_count(self) -> int:
        return self._active

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        self.emit(event_type, payload)

    def _error(
        self,
        *,
        tool: str,
        tool_call_id: str,
        error_type: str,
        message: str,
        retryable: bool = False,
        details: Any = None,
        attempt: int = 0,
    ) -> ToolError:
        return ToolError(
            type=error_type,
            message=message,
            retryable=retryable,
            details=details,
            attempt=attempt or None,
        )

    async def _is_allowed(self, spec: ToolDescriptor, args: BaseModel) -> bool:
        if self.authorizer is None:
            return True
        try:
            allowed = self.authorizer(spec, args)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            return bool(allowed)
        except Exception as exc:  # authorization failure must fail closed
            raise PermissionDeniedError(f"权限策略异常：{type(exc).__name__}") from exc

    async def execute(
        self,
        tool_name: str,
        raw_arguments: str | dict[str, Any],
        *,
        context: ToolCallContext,
    ) -> ToolOutcome:
        """Validate, authorize and run a single invocation; never raise tool errors."""
        started = time.perf_counter()
        args_sha256 = canonical_arguments(raw_arguments)[1]
        spec = self.registry.get(tool_name)
        if spec is None:
            outcome = ToolOutcome(
                ok=False,
                tool=tool_name,
                tool_call_id=context.tool_call_id,
                error=self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="unknown_tool",
                    message="没有注册该工具",
                ),
                attempts=0,
            )
            self._emit("tool_finished", outcome.model_dump(mode="json"))
            return outcome

        args, validation_errors = spec.validate(raw_arguments)
        if validation_errors:
            outcome = ToolOutcome(
                ok=False,
                tool=tool_name,
                tool_call_id=context.tool_call_id,
                error=self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="invalid_arguments",
                    message="工具参数不符合声明的 Schema",
                    details={"errors": validation_errors},
                ),
                attempts=0,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            self._emit("tool_finished", outcome.model_dump(mode="json"))
            return outcome

        assert args is not None
        normalized = args.model_dump(mode="json")
        args_sha256 = canonical_arguments(normalized)[1]
        try:
            allowed = await self._is_allowed(spec, args)
        except PermissionDeniedError as exc:
            allowed = False
            permission_error = exc
        else:
            permission_error = None
        if not allowed:
            outcome = ToolOutcome(
                ok=False,
                tool=tool_name,
                tool_call_id=context.tool_call_id,
                error=self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="permission_denied",
                    message="当前策略不允许调用该工具",
                    details=(
                        {"reason": str(permission_error)[:200]}
                        if permission_error is not None
                        else None
                    ),
                ),
                attempts=0,
            )
            self._emit("tool_finished", outcome.model_dump(mode="json"))
            return outcome

        attempts = 0
        last_error: ToolError | None = None
        while attempts <= spec.policy.max_retries:
            attempts += 1
            attempt_context = context.for_attempt(attempts)
            self._emit(
                "tool_started",
                {
                    "tool": tool_name,
                    "tool_call_id": context.tool_call_id,
                    "attempt": attempts,
                    "args_sha256": args_sha256,
                },
            )
            try:
                raw_result = await asyncio.wait_for(
                    spec.handler(args, attempt_context),
                    timeout=spec.policy.timeout_seconds,
                )
                encoded = json.dumps(raw_result, ensure_ascii=False, default=str)
                if len(encoded) > self.max_output_chars:
                    raise OutputBudgetExceeded(
                        f"工具结果 {len(encoded)} 字符，超过预算 {self.max_output_chars}"
                    )
                outcome = ToolOutcome(
                    ok=True,
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    data=raw_result,
                    attempts=attempts,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                self._emit(
                    "tool_attempt_succeeded",
                    {
                        "tool": tool_name,
                        "tool_call_id": context.tool_call_id,
                        "attempt": attempts,
                    },
                )
                self._emit("tool_finished", outcome.model_dump(mode="json"))
                return outcome
            except asyncio.CancelledError:
                self._emit(
                    "tool_cancelled",
                    {
                        "tool": tool_name,
                        "tool_call_id": context.tool_call_id,
                        "attempt": attempts,
                    },
                )
                raise
            except asyncio.TimeoutError:
                last_error = self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="timeout",
                    message="工具调用超时",
                    retryable=spec.policy.read_only,
                    attempt=attempts,
                )
            except OutputBudgetExceeded as exc:
                last_error = self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="output_budget_exceeded",
                    message=str(exc),
                    attempt=attempts,
                )
            except TransientToolError as exc:
                last_error = self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="transient_error",
                    message=str(exc) or "临时失败",
                    retryable=spec.policy.read_only,
                    details=exc.details,
                    attempt=attempts,
                )
            except ToolExecutionError as exc:
                last_error = self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type=exc.error_type,
                    message=str(exc) or "工具执行失败",
                    retryable=False,
                    details=exc.details,
                    attempt=attempts,
                )
            except Exception as exc:  # unknown exceptions are not blindly retried
                last_error = self._error(
                    tool=tool_name,
                    tool_call_id=context.tool_call_id,
                    error_type="permanent_error",
                    message="工具执行失败",
                    details={"exception_type": type(exc).__name__},
                    attempt=attempts,
                )

            assert last_error is not None
            can_retry = (
                spec.policy.read_only
                and last_error.retryable
                and attempts <= spec.policy.max_retries
                and last_error.type != "output_budget_exceeded"
            )
            if can_retry:
                delay = spec.policy.backoff_base_seconds * (2 ** (attempts - 1))
                self._emit(
                    "tool_attempt_failed",
                    {
                        "tool": tool_name,
                        "tool_call_id": context.tool_call_id,
                        "attempt": attempts,
                        "error_type": last_error.type,
                        "will_retry": True,
                    },
                )
                self._emit(
                    "tool_retry_scheduled",
                    {
                        "tool": tool_name,
                        "tool_call_id": context.tool_call_id,
                        "attempt": attempts,
                        "next_attempt": attempts + 1,
                        "delay_ms": int(delay * 1000),
                    },
                )
                try:
                    await self.backoff_sleep(delay)
                except asyncio.CancelledError:
                    self._emit(
                        "tool_cancelled",
                        {
                            "tool": tool_name,
                            "tool_call_id": context.tool_call_id,
                            "attempt": attempts,
                        },
                    )
                    raise
                continue

            outcome = ToolOutcome(
                ok=False,
                tool=tool_name,
                tool_call_id=context.tool_call_id,
                error=last_error,
                attempts=attempts,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            if last_error.retryable:
                last_error = last_error.model_copy(update={"retryable": False})
                outcome.error = last_error
            self._emit(
                "tool_attempt_failed",
                {
                    "tool": tool_name,
                    "tool_call_id": context.tool_call_id,
                    "attempt": attempts,
                    "error_type": last_error.type,
                    "will_retry": False,
                },
            )
            self._emit("tool_finished", outcome.model_dump(mode="json"))
            return outcome

        raise AssertionError("unreachable: scheduler loop must return")

    async def execute_batch(
        self,
        tasks: list[dict[str, Any]] | BatchRequest,
        *,
        context: ToolCallContext,
    ) -> dict[str, Any]:
        """Run only explicitly independent read-only tasks with bounded concurrency.

        Results are always returned in request order. A bad/unsafe request is
        rejected before *any* task starts, so a batch is all-or-nothing at admission.
        Individual tasks can still fail; their slots contain structured errors and
        all completed results are kept.
        """
        if isinstance(tasks, BatchRequest):
            request = tasks
        else:
            request = BatchRequest(tasks=tasks)
        prepared: list[tuple[int, ToolDescriptor, BaseModel, dict[str, Any]]] = []
        admission_errors: list[dict[str, Any]] = []
        for index, task in enumerate(request.tasks):
            spec = self.registry.get(task.tool)
            if spec is None:
                admission_errors.append({"index": index, "type": "unknown_tool", "tool": task.tool})
                continue
            if not (spec.policy.read_only and spec.policy.concurrency_safe):
                admission_errors.append(
                    {"index": index, "type": "unsafe_batch_tool", "tool": task.tool}
                )
                continue
            args, errors = spec.validate(task.arguments)
            if errors:
                admission_errors.append(
                    {"index": index, "type": "invalid_arguments", "tool": task.tool, "errors": errors}
                )
                continue
            assert args is not None
            prepared.append((index, spec, args, args.model_dump(mode="json")))
        if admission_errors:
            raise ValueError(json.dumps(admission_errors, ensure_ascii=False))

        results: list[ToolOutcome | None] = [None] * len(prepared)
        semaphore = asyncio.Semaphore(self.max_concurrency)
        batch_id = f"{context.tool_call_id}:batch"

        async def run_one(index: int, spec: ToolDescriptor, normalized: dict[str, Any]) -> None:
            task_call_id = f"{context.tool_call_id}:{index + 1}"
            task_context = ToolCallContext(
                run_id=context.run_id,
                tool_call_id=task_call_id,
                idempotency_key=context.idempotency_key,
            )
            async with semaphore:
                self._active += 1
                self.peak_active = max(self.peak_active, self._active)
                self._emit(
                    "scheduler_active_changed",
                    {
                        "batch_id": batch_id,
                        "active": self._active,
                        "peak": self.peak_active,
                        "limit": self.max_concurrency,
                        "task_index": index,
                    },
                )
                try:
                    outcome = await self.execute(
                        spec.name,
                        normalized,
                        context=task_context,
                    )
                    results[index] = outcome
                finally:
                    self._active -= 1
                    self._emit(
                        "scheduler_active_changed",
                        {
                            "batch_id": batch_id,
                            "active": self._active,
                            "peak": self.peak_active,
                            "limit": self.max_concurrency,
                            "task_index": index,
                        },
                    )

        async def runner() -> None:
            coroutines = [
                run_one(index, spec, normalized)
                for index, (_original_index, spec, _args, normalized) in enumerate(prepared)
            ]
            tasks = [asyncio.create_task(coro) for coro in coroutines]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for pending in tasks:
                    if not pending.done():
                        pending.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        await runner()
        final = [item for item in results if item is not None]
        assert len(final) == len(prepared)
        return {
            "kind": "batch",
            "batch_id": batch_id,
            "max_concurrency": self.max_concurrency,
            "peak_active": self.peak_active,
            "ok": all(item.ok for item in final),
            "results": [item.model_dump(mode="json") for item in final],
        }
