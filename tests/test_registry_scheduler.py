from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel, Field

from miniagent_runtime import (
    BatchRequest,
    PermanentToolError,
    ToolCallContext,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
    ToolScheduler,
    TransientToolError,
)


class NumberArgs(BaseModel):
    value: int = Field(ge=1)
    label: str = "x"


class DelayArgs(BaseModel):
    label: str
    delay: float


def _ctx(call_id: str = "call-1") -> ToolCallContext:
    return ToolCallContext(run_id="run-test", tool_call_id=call_id, idempotency_key="idem")


async def _noop(_args, _ctx):
    return {"ok": True}


def _register(
    registry: ToolRegistry, name: str, handler, policy: ToolPolicy | None = None
) -> None:
    registry.register(
        ToolDescriptor(
            name=name,
            description="test tool",
            args_model=NumberArgs,
            handler=handler,
            policy=policy
            or ToolPolicy(
                read_only=True,
                concurrency_safe=True,
                timeout_seconds=1.0,
                max_retries=0,
            ),
        )
    )


def test_register_rejects_duplicate_and_unsafe_policies():
    registry = ToolRegistry()
    _register(registry, "one", _noop)
    with pytest.raises(ValueError, match="工具已注册"):
        _register(registry, "one", _noop)
    with pytest.raises(ValueError, match="非法工具名"):
        _register(registry, "bad-name", _noop)
    with pytest.raises(ValueError, match="并发"):
        ToolPolicy(read_only=False, concurrency_safe=True)
    with pytest.raises(ValueError, match="重试"):
        ToolPolicy(read_only=False, max_retries=2)
    with pytest.raises(ValueError, match="审批"):
        ToolPolicy(read_only=False, needs_approval=False)
    # Defaults are conservative: a read-only tool is serial unless explicitly opted in.
    assert ToolPolicy(read_only=True).concurrency_safe is False
    assert ToolPolicy().needs_approval is True


async def test_validation_rejects_bad_types_and_extra_fields_without_calling_handler():
    registry = ToolRegistry()
    called: list[Any] = []

    async def handler(args, ctx):
        called.append(args)
        return {"ok": True}

    _register(registry, "number", handler)
    scheduler = ToolScheduler(registry)

    bad_type = await scheduler.execute("number", {"value": "not-int"}, context=_ctx())
    assert bad_type.ok is False
    assert bad_type.error is not None and bad_type.error.type == "invalid_arguments"
    assert any(e["type"] in {"int_parsing", "int_type"} for e in bad_type.error.details["errors"])

    extra = await scheduler.execute(
        "number", {"value": 1, "unexpected_field": True}, context=_ctx()
    )
    assert extra.ok is False
    assert extra.error.type == "invalid_arguments"
    assert extra.error.details["errors"][0]["type"] == "extra_forbidden"
    assert called == []
    assert extra.attempts == 0


async def test_unknown_tool_permission_denied_and_schema():
    registry = ToolRegistry()
    called: list[Any] = []

    async def handler(args, ctx):
        called.append(args)
        return {"ok": True}

    _register(registry, "number", handler)
    scheduler = ToolScheduler(
        registry, authorizer=lambda spec, args: spec.name == "allowed_only"
    )
    unknown = await scheduler.execute("missing", {}, context=_ctx())
    assert unknown.ok is False
    assert unknown.error.type == "unknown_tool"
    denied = await scheduler.execute("number", {"value": 1}, context=_ctx())
    assert denied.ok is False
    assert denied.error.type == "permission_denied"
    assert called == []
    schema = registry.get("number").json_schema()
    assert "value" in schema["properties"]
    assert "required" in schema


async def test_bounded_concurrency_peak_two_with_out_of_order_completion():
    registry = ToolRegistry()
    records: dict[str, Any] = {"started": [], "finished": [], "active": 0, "peak": 0}
    two_started = asyncio.Event()

    async def work(args: DelayArgs, ctx):
        records["active"] += 1
        records["peak"] = max(records["peak"], records["active"])
        records["started"].append(args.label)
        if len(records["started"]) == 2:
            two_started.set()
        try:
            # Only the two tasks admitted by the semaphore wait for each other;
            # a broken unbounded gather would also let the third start (peak 3).
            await asyncio.wait_for(two_started.wait(), timeout=2)
            await asyncio.sleep(args.delay)
            return {"label": args.label, "active_at_return": records["active"]}
        finally:
            records["finished"].append(args.label)
            records["active"] -= 1

    registry.register(
        ToolDescriptor(
            name="work",
            description="bounded test worker",
            args_model=DelayArgs,
            handler=work,
            policy=ToolPolicy(
                read_only=True,
                concurrency_safe=True,
                timeout_seconds=5.0,
                max_retries=0,
            ),
        )
    )
    emitted: list[tuple[str, dict[str, Any]]] = []
    scheduler = ToolScheduler(
        registry,
        emit=lambda event_type, payload: emitted.append((event_type, payload)),
        max_concurrency=2,
    )
    request = BatchRequest(
        tasks=[
            {"tool": "work", "arguments": {"label": "a", "delay": 0.06}},
            {"tool": "work", "arguments": {"label": "b", "delay": 0.005}},
            {"tool": "work", "arguments": {"label": "c", "delay": 0.001}},
        ]
    )
    data = await scheduler.execute_batch(request, context=_ctx("batch-1"))
    labels = [item["data"]["label"] for item in data["results"]]
    call_ids = [item["tool_call_id"] for item in data["results"]]

    assert data["peak_active"] == 2
    assert records["peak"] == 2
    assert scheduler.peak_active == 2
    assert scheduler.active_count == 0
    assert records["active"] == 0
    assert labels == ["a", "b", "c"]  # stable request order
    assert call_ids == ["batch-1:1", "batch-1:2", "batch-1:3"]
    assert records["finished"][-1] == "a"  # slow first task still finishes last
    peaks = [p["peak"] for kind, p in emitted if kind == "scheduler_active_changed"]
    assert max(peaks) == 2
    assert all(p["active"] <= p["limit"] == 2 for kind, p in emitted if kind == "scheduler_active_changed")
    assert all(item["ok"] for item in data["results"])


async def test_batch_rejects_writes_and_serial_tools_before_any_start():
    registry = ToolRegistry()
    called: list[str] = []

    async def handler(args, ctx):
        called.append(ctx.tool_call_id)
        return {"ok": True}

    registry.register(
        ToolDescriptor(
            name="writer",
            description="write",
            args_model=NumberArgs,
            handler=handler,
            policy=ToolPolicy(read_only=False, needs_approval=True),
        )
    )
    _register(
        registry,
        "serial_reader",
        handler,
        ToolPolicy(read_only=True, concurrency_safe=False),
    )
    scheduler = ToolScheduler(registry, max_concurrency=2)
    for name in ("writer", "serial_reader"):
        with pytest.raises(ValueError):
            await scheduler.execute_batch(
                [{"tool": name, "arguments": {"value": 1}}],
                context=_ctx(),
            )
    assert called == []


async def test_readonly_retry_exactly_three_calls_then_success():
    registry = ToolRegistry()
    calls = 0
    sleeps: list[float] = []

    async def flaky(args, ctx):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TransientToolError("temporary upstream hiccup")
        return {"value": args.value, "calls": calls}

    _register(
        registry,
        "flaky",
        flaky,
        ToolPolicy(
            read_only=True,
            concurrency_safe=False,
            timeout_seconds=1.0,
            max_retries=2,
            backoff_base_seconds=0.0,
        ),
    )
    events: list[tuple[str, dict[str, Any]]] = []
    scheduler = ToolScheduler(
        registry, emit=lambda kind, payload: events.append((kind, payload))
    )

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    scheduler.backoff_sleep = fake_sleep
    outcome = await scheduler.execute("flaky", {"value": 7}, context=_ctx())
    assert outcome.ok is True
    assert outcome.attempts == 3
    assert calls == 3
    assert outcome.data == {"value": 7, "calls": 3}
    assert sleeps == [0.0, 0.0]
    assert sum(kind == "tool_started" for kind, _ in events) == 3
    assert sum(kind == "tool_retry_scheduled" for kind, _ in events) == 2
    assert events[-1][0] == "tool_finished" and events[-1][1]["ok"] is True


async def test_permanent_error_is_not_retried_even_if_retry_budget_exists():
    registry = ToolRegistry()
    calls = 0

    async def broken(args, ctx):
        nonlocal calls
        calls += 1
        raise PermanentToolError("bad data forever")

    _register(
        registry,
        "broken",
        broken,
        ToolPolicy(
            read_only=True,
            concurrency_safe=False,
            max_retries=5,
            backoff_base_seconds=0.0,
        ),
    )
    scheduler = ToolScheduler(registry)
    scheduler.backoff_sleep = lambda _delay: asyncio.sleep(0)
    outcome = await scheduler.execute("broken", {"value": 1}, context=_ctx())
    assert outcome.ok is False
    assert outcome.error.type == "permanent_error"
    assert outcome.attempts == 1 and calls == 1


async def test_timeout_returns_structured_error():
    registry = ToolRegistry()
    entered = asyncio.Event()

    async def slow(args, ctx):
        entered.set()
        await asyncio.sleep(1)
        return {"ok": True}

    _register(
        registry,
        "slow",
        slow,
        ToolPolicy(read_only=True, concurrency_safe=True, timeout_seconds=0.02, max_retries=0),
    )
    outcome = await ToolScheduler(registry).execute("slow", {"value": 1}, context=_ctx())
    assert outcome.ok is False
    assert outcome.error.type == "timeout"
    assert outcome.attempts == 1
    assert entered.is_set()


async def test_cancel_batch_cleans_children_and_releases_quota():
    registry = ToolRegistry()
    entered = 0
    entered_enough = asyncio.Event()
    released: list[str] = []

    async def hanging(args: DelayArgs, ctx):
        nonlocal entered
        entered += 1
        if entered == 2:
            entered_enough.set()
        try:
            await asyncio.sleep(10)
        finally:
            released.append(args.label)
        return {"label": args.label}

    registry.register(
        ToolDescriptor(
            name="hang",
            description="hang",
            args_model=DelayArgs,
            handler=hanging,
            policy=ToolPolicy(
                read_only=True,
                concurrency_safe=True,
                timeout_seconds=30.0,
                max_retries=0,
            ),
        )
    )
    scheduler = ToolScheduler(registry, max_concurrency=2)
    task = asyncio.create_task(
        scheduler.execute_batch(
            [
                {"tool": "hang", "arguments": {"label": "a", "delay": 0}},
                {"tool": "hang", "arguments": {"label": "b", "delay": 0}},
                {"tool": "hang", "arguments": {"label": "c", "delay": 0}},
            ],
            context=_ctx(),
        )
    )
    await asyncio.wait_for(entered_enough.wait(), timeout=2)
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert entered == 2
    assert len(released) == 2
    assert scheduler.active_count == 0
    assert scheduler.peak_active == 2
