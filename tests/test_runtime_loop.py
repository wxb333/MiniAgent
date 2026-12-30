from __future__ import annotations

import asyncio
import json
from typing import Any

from agents.testing import ModelStep, ScriptedModel
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from pydantic import BaseModel

from miniagent_runtime import (
    AgentRuntime,
    ModelConfigurationError,
    RuntimeSettings,
    Store,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
)


class NumberArgs(BaseModel):
    value: int


def final_items(text: str):
    return [
        ResponseOutputMessage(
            id="msg-final",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
    ]


def call_items(name: str, arguments: dict[str, Any], call_id: str = "call-1"):
    return [
        ResponseFunctionToolCall(
            id=f"fc-{call_id}",
            type="function_call",
            call_id=call_id,
            name=name,
            arguments=json.dumps(arguments),
            status="completed",
        )
    ]


def has_tool_output(call: Any) -> bool:
    return any(item.get("type") == "function_call_output" for item in call.input)


def output_count(call: Any) -> int:
    return sum(1 for item in call.input if item.get("type") == "function_call_output")


def make_runtime(
    tmp_path,
    *,
    handler=None,
    model_steps: int | None = None,
    responder=None,
    registry: ToolRegistry | None = None,
    policy: ToolPolicy | None = None,
    settings: RuntimeSettings | None = None,
    model_factory=None,
):
    registry = registry or ToolRegistry()
    calls: list[int] = []
    if handler is None:
        async def handler(args: NumberArgs, ctx):
            calls.append(args.value)
            return {"value": args.value, "call_number": len(calls)}

        registry.register(
            ToolDescriptor(
                name="number",
                description="record a number",
                args_model=NumberArgs,
                handler=handler,
                policy=policy
                or ToolPolicy(
                    read_only=True,
                    concurrency_safe=True,
                    timeout_seconds=1.0,
                    max_retries=0,
                    required=True,
                ),
            )
        )
    store = Store(tmp_path / "state.sqlite3")
    if model_factory is None:
        if responder is None:
            def responder(call):
                if output_count(call) == 0:
                    return call_items("number", {"value": 1})
                return final_items("done")
        steps = model_steps if model_steps is not None else 12
        model_factory = lambda mode, run_id: ScriptedModel(
            [ModelStep.respond(responder) for _ in range(steps)]
        )
    runtime = AgentRuntime(
        store=store,
        registry=registry,
        model_factory=model_factory,
        instructions="test runtime",
        settings=settings or RuntimeSettings(),
    )
    return runtime, store, calls


async def test_zero_tool_calls_success_without_any_tool_event(tmp_path):
    runtime, store, calls = make_runtime(
        tmp_path,
        responder=lambda call: final_items("无需工具"),
    )
    try:
        record = await runtime.run_now("hello")
        assert record.status.value == "succeeded"
        assert record.final_answer == "无需工具"
        assert calls == []
        event_types = [event.type for event in store.events_after(record.run_id)]
        assert "model_started" in event_types and "model_finished" in event_types
        assert "tool_started" not in event_types and "tool_finished" not in event_types
    finally:
        await runtime.shutdown()
        store.close()


async def test_multiple_sequential_tool_calls_share_observations(tmp_path):
    runtime, store, calls = make_runtime(tmp_path)

    def responder(call):
        seen = output_count(call)
        if seen == 0:
            return call_items("number", {"value": 11}, "call-a")
        if seen == 1:
            return call_items("number", {"value": 22}, "call-b")
        return final_items(f"已处理 {seen} 个观察")

    runtime.model_factory = lambda mode, run_id: ScriptedModel(
        [ModelStep.respond(responder) for _ in range(10)]
    )
    try:
        record = await runtime.run_now("two tools")
        assert record.status.value == "succeeded"
        assert calls == [11, 22]
        assert record.final_answer == "已处理 2 个观察"
        events = store.events_after(record.run_id)
        assert sum(e.type == "tool_finished" for e in events) == 2
        assert sum(e.type == "model_started" for e in events) == 3
    finally:
        await runtime.shutdown()
        store.close()


async def test_max_turns_is_terminal_failure_and_reason_is_structured(tmp_path):
    runtime, store, calls = make_runtime(
        tmp_path,
        settings=RuntimeSettings(max_turns=2),
    )

    def responder(call):
        # Always a fresh argument so this exercises the turn budget, not the duplicate guard.
        return call_items(
            "number",
            {"value": output_count(call) + 1},
            f"turn-call-{output_count(call) + 1}",
        )

    runtime.model_factory = lambda mode, run_id: ScriptedModel(
        [ModelStep.respond(responder) for _ in range(10)]
    )
    try:
        record = await runtime.run_now("loop")
        assert record.status.value == "failed"
        assert record.terminal_reason == "max_turns_exceeded"
        events = store.events_after(record.run_id)
        assert any(e.type == "run_failed" and e.payload["reason"] == "max_turns_exceeded" for e in events)
        assert record.final_answer is None
    finally:
        await runtime.shutdown()
        store.close()


async def test_duplicate_no_progress_stops_before_executing_third_call(tmp_path):
    runtime, store, calls = make_runtime(
        tmp_path,
        settings=RuntimeSettings(duplicate_threshold=2, max_turns=10),
    )

    def responder(call):
        return call_items(
            "number",
            {"value": 5},
            f"same-args-different-call-{output_count(call) + 1}",
        )

    runtime.model_factory = lambda mode, run_id: ScriptedModel(
        [ModelStep.respond(responder) for _ in range(10)]
    )
    try:
        record = await runtime.run_now("repeat")
        assert record.status.value == "failed"
        assert record.terminal_reason == "duplicate_no_progress"
        assert calls == [5, 5]
        assert "duplicate_no_progress" in {
            e.payload.get("reason") for e in store.events_after(record.run_id)
        }
    finally:
        await runtime.shutdown()
        store.close()


async def test_invalid_arguments_are_structured_and_cannot_be_bypassed_by_final_text(tmp_path):
    runtime, store, calls = make_runtime(tmp_path)

    def responder(call):
        if output_count(call) == 0:
            return call_items("number", {"value": "not-an-int"}, "bad-call")
        return final_items("我成功了！")

    runtime.model_factory = lambda mode, run_id: ScriptedModel(
        [ModelStep.respond(responder) for _ in range(8)]
    )
    try:
        record = await runtime.run_now("invalid args")
        assert calls == []
        assert record.status.value == "failed"
        assert record.terminal_reason == "required_tool_failed"
        assert record.final_answer is None
        events = store.events_after(record.run_id)
        failed = [e for e in events if e.type == "tool_finished" and not e.payload["ok"]]
        assert failed and failed[0].payload["error"]["type"] == "invalid_arguments"
    finally:
        await runtime.shutdown()
        store.close()


async def test_unknown_tool_gets_error_observation_and_unresolved_failure_blocks_success(tmp_path):
    runtime, store, calls = make_runtime(tmp_path)

    def responder(call):
        if output_count(call) == 0:
            return call_items("not_registered", {}, "ghost-call")
        return final_items("虽然没调用工具，但我说完成了")

    runtime.model_factory = lambda mode, run_id: ScriptedModel(
        [ModelStep.respond(responder) for _ in range(8)]
    )
    try:
        record = await runtime.run_now("unknown tool")
        assert record.status.value == "failed"
        assert record.terminal_reason == "required_tool_failed"
        assert record.final_answer is None
        events = store.events_after(record.run_id)
        assert any(e.type == "model_tool_rejected" and e.payload["tool"] == "not_registered" for e in events)
        assert not any(e.type == "run_succeeded" for e in events)
    finally:
        await runtime.shutdown()
        store.close()


async def test_cancel_running_run_marks_cancelled_and_cleans_task(tmp_path):
    registry = ToolRegistry()
    started = asyncio.Event()
    released = asyncio.Event()

    class SlowArgs(BaseModel):
        value: int

    async def slow(args: SlowArgs, ctx):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            released.set()
        return {"value": args.value}

    registry.register(
        ToolDescriptor(
            name="slow",
            description="slow tool",
            args_model=SlowArgs,
            handler=slow,
            policy=ToolPolicy(
                read_only=True,
                concurrency_safe=True,
                timeout_seconds=30.0,
                max_retries=0,
            ),
        )
    )
    store = Store(tmp_path / "cancel.sqlite3")
    runtime = AgentRuntime(
        store=store,
        registry=registry,
        model_factory=lambda mode, run_id: ScriptedModel(
            [
                ModelStep.respond(lambda call: call_items("slow", {"value": 1}, "slow-call")),
                ModelStep.respond(lambda call: final_items("done")),
            ]
        ),
        instructions="test cancel",
        settings=RuntimeSettings(total_timeout_seconds=30),
    )
    try:
        record = await runtime.create_run("cancel this")
        await asyncio.wait_for(started.wait(), timeout=2)
        record = await runtime.cancel_run(record.run_id)
        assert record.status.value == "cancelled"
        assert record.terminal_reason == "cancelled_by_user"
        await asyncio.wait_for(released.wait(), timeout=2)
        events = store.events_after(record.run_id)
        assert any(e.type == "tool_cancelled" for e in events)
        assert any(e.type == "run_cancelled" for e in events)
        assert record.run_id not in runtime._tasks
    finally:
        await runtime.shutdown()
        store.close()


async def test_total_deadline_fails_safely(tmp_path):
    registry = ToolRegistry()

    class SlowArgs(BaseModel):
        value: int

    async def slow(args: SlowArgs, ctx):
        await asyncio.sleep(5)
        return {"value": args.value}

    registry.register(
        ToolDescriptor(
            name="slow",
            description="slow tool",
            args_model=SlowArgs,
            handler=slow,
            policy=ToolPolicy(read_only=True, concurrency_safe=True, timeout_seconds=10),
        )
    )
    store = Store(tmp_path / "deadline.sqlite3")
    runtime = AgentRuntime(
        store=store,
        registry=registry,
        model_factory=lambda mode, run_id: ScriptedModel(
            [
                ModelStep.respond(lambda call: call_items("slow", {"value": 1}, "slow-call")),
                ModelStep.respond(lambda call: final_items("done")),
            ]
        ),
        instructions="test deadline",
        settings=RuntimeSettings(total_timeout_seconds=0.1),
    )
    try:
        record = await runtime.create_run("deadline")
        record = await runtime.wait_for_run(record.run_id, timeout=4)
        assert record.status.value == "failed"
        assert record.terminal_reason == "deadline_exceeded"
        assert record.final_answer is None
    finally:
        await runtime.shutdown()
        store.close()


async def test_missing_real_model_configuration_is_a_clear_failed_run(tmp_path):
    def factory(mode, run_id):
        raise ModelConfigurationError("未配置真实模型")

    runtime, store, _calls = make_runtime(tmp_path, model_factory=factory)
    try:
        record = await runtime.run_now("hello", mode="real")
        assert record.status.value == "failed"
        assert record.terminal_reason == "model_configuration_error"
        assert record.error["message"] == "未配置真实模型"
    finally:
        await runtime.shutdown()
        store.close()
