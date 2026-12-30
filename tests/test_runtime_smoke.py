from __future__ import annotations

import json

from agents.testing import ModelStep, ScriptedModel
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from pydantic import BaseModel

from miniagent_runtime import AgentRuntime, RuntimeSettings, Store, ToolPolicy, ToolRegistry


class EchoArgs(BaseModel):
    text: str


def _final(text: str):
    return [
        ResponseOutputMessage(
            id="msg-final",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
    ]


def _call():
    return [
        ResponseFunctionToolCall(
            id="fc-1",
            type="function_call",
            call_id="call-1",
            name="echo",
            arguments=json.dumps({"text": "hello"}),
            status="completed",
        )
    ]


def responder(call):
    if any(item.get("type") == "function_call_output" for item in call.input):
        return _final("完成")
    return _call()


async def _run(tmp_path, scripts: int = 1):
    registry = ToolRegistry()
    calls: list[str] = []

    @registry.tool(
        name="echo",
        description="echo",
        args_model=EchoArgs,
        policy=ToolPolicy(read_only=True, concurrency_safe=True),
    )
    async def echo(args: EchoArgs, ctx):
        calls.append(args.text)
        return {"echo": args.text}

    store = Store(tmp_path / "state.sqlite3")
    runtime = AgentRuntime(
        store=store,
        registry=registry,
        model_factory=lambda mode, run_id: ScriptedModel(
            [ModelStep.respond(responder) for _ in range(8)]
        ),
        instructions="test",
        settings=RuntimeSettings(),
    )
    return runtime, store, calls


async def test_echo_round_trip(tmp_path):
    runtime, store, calls = await _run(tmp_path)
    record = await runtime.create_run("echo hello")
    record = await runtime.wait_for_run(record.run_id, timeout=5)
    if record.status.value != "succeeded":
        for event in store.events_after(record.run_id):
            print("EVENT", event.model_dump_json())
    assert record.status.value == "succeeded", (record.error, record.terminal_reason)
    assert calls == ["hello"]
    events = store.events_after(record.run_id)
    types = [event.type for event in events]
    assert "tool_started" in types and "tool_finished" in types
    assert "run_succeeded" in types
    assert record.final_answer == "完成"
    await runtime.shutdown()
    store.close()
