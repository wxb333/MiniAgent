from __future__ import annotations

import json
from typing import Any

from agents import SQLiteSession
from agents.testing import ModelStep, ScriptedModel
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from pydantic import BaseModel

from miniagent_runtime import (
    AgentRuntime,
    RuntimeSettings,
    Store,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
    trim_model_input,
)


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


def _call(text: str, call_id: str):
    return [
        ResponseFunctionToolCall(
            id=f"fc-{call_id}",
            type="function_call",
            call_id=call_id,
            name="echo",
            arguments=json.dumps({"text": text}, ensure_ascii=False),
            status="completed",
        )
    ]


def _last_user_text(call: Any) -> str:
    for item in reversed(call.input):
        if item.get("role") == "user":
            content = item.get("content", "")
            if isinstance(content, list):
                return "".join(part.get("text", "") for part in content if isinstance(part, dict))
            return str(content)
    return ""


def _current_outputs(call: Any) -> list[dict[str, Any]]:
    last_user = -1
    for index, item in enumerate(call.input):
        if item.get("role") == "user":
            last_user = index
    return [
        item
        for item in call.input[last_user + 1 :]
        if item.get("type") == "function_call_output"
    ]


def _echo_responder(call: Any):
    text = _last_user_text(call)
    outputs = _current_outputs(call)
    if not outputs:
        # Unique call IDs are required by the SDK across turns.
        return _call(text, f"call-{abs(hash((text, len(call.input))))}")
    data = json.loads(outputs[-1]["output"])
    return _final("ECHO:" + data["data"]["echo"])


def _make_runtime(tmp_path, *, budget: int = 900):
    registry = ToolRegistry()
    calls: list[str] = []

    @registry.tool(
        name="echo",
        description="echo text",
        args_model=EchoArgs,
        policy=ToolPolicy(read_only=True, concurrency_safe=True, timeout_seconds=1),
    )
    async def echo(args: EchoArgs, ctx):
        calls.append(args.text)
        return {"echo": args.text}

    models: list[ScriptedModel] = []
    store = Store(tmp_path / "sessions.sqlite3")

    def factory(mode: str, run_id: str):
        model = ScriptedModel([ModelStep.respond(_echo_responder) for _ in range(8)])
        models.append(model)
        return model

    runtime = AgentRuntime(
        store=store,
        registry=registry,
        model_factory=factory,
        instructions="session test",
        settings=RuntimeSettings(context_char_budget=budget, max_turns=6),
    )
    return runtime, store, calls, models


def _pairing_ok(items: list[dict[str, Any]]) -> bool:
    calls = {i["call_id"] for i in items if i.get("type") == "function_call"}
    outputs = {i["call_id"] for i in items if i.get("type") == "function_call_output"}
    return calls == outputs


def test_trim_model_input_never_splits_a_tool_call_from_its_result():
    items = [
        {"role": "user", "content": "turn one " + "甲" * 20},
        {"type": "function_call", "name": "lookup", "call_id": "c1", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "first-result"},
        {"role": "assistant", "content": [{"type": "output_text", "text": "first-answer"}]},
        {"role": "user", "content": "turn two " + "乙" * 20},
        {"type": "function_call", "name": "lookup", "call_id": "c2", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c2", "output": "second-result"},
        {"role": "assistant", "content": [{"type": "output_text", "text": "second-answer"}]},
    ]
    original_snapshot = json.loads(json.dumps(items, ensure_ascii=False))
    latest = items[4:]
    latest_chars = sum(len(json.dumps(item, ensure_ascii=False)) for item in latest)
    kept, report = trim_model_input(items, latest_chars + 10)
    assert kept == latest
    assert report["over_budget"] is False
    assert report["dropped_items"] == 4 and report["dropped_turns"] == 1
    assert _pairing_ok(kept)
    assert "turn one" not in json.dumps(kept, ensure_ascii=False)
    assert items == original_snapshot  # filter never mutates persistent history

    # Even when the newest turn alone exceeds the budget, keep it whole.
    tiny, tiny_report = trim_model_input(items, 10)
    assert tiny == latest
    assert tiny_report["over_budget"] is True
    assert _pairing_ok(tiny)


async def test_two_sessions_do_not_share_messages(tmp_path):
    runtime, store, calls, models = _make_runtime(tmp_path)
    try:
        alpha = await runtime.run_now("alpha-only-message", mode="offline")
        beta = await runtime.run_now("beta-only-message", mode="offline")
        assert alpha.session_id != beta.session_id
        assert alpha.final_answer == "ECHO:alpha-only-message"
        assert beta.final_answer == "ECHO:beta-only-message"
        assert set(calls) == {"alpha-only-message", "beta-only-message"}

        session_a = SQLiteSession(alpha.session_id, store.db_path)
        session_b = SQLiteSession(beta.session_id, store.db_path)
        try:
            items_a = await session_a.get_items()
            items_b = await session_b.get_items()
        finally:
            session_a.close()
            session_b.close()
        json_a = json.dumps(items_a, ensure_ascii=False)
        json_b = json.dumps(items_b, ensure_ascii=False)
        assert "alpha-only-message" in json_a and "beta-only-message" not in json_a
        assert "beta-only-message" in json_b and "alpha-only-message" not in json_b
    finally:
        await runtime.shutdown()
        store.close()


async def test_long_history_is_trimmed_for_model_view_but_persisted_in_full(tmp_path):
    runtime, store, calls, models = _make_runtime(tmp_path, budget=900)
    session_id = "one-long-session"
    try:
        long_suffix = "这是一段较长的用户描述-" + "长" * 35
        first = await runtime.run_now(f"第一轮-{long_suffix}", session_id=session_id)
        second = await runtime.run_now(f"第二轮-{long_suffix}", session_id=session_id)
        third = await runtime.run_now(f"第三轮-{long_suffix}", session_id=session_id)
        assert [r.status.value for r in (first, second, third)] == ["succeeded"] * 3

        # Stock SQLiteSession still has every original turn.
        session = SQLiteSession(session_id, store.db_path)
        try:
            history = await session.get_items()
        finally:
            session.close()
        assert len(history) == 12  # 4 items per turn × 3 turns
        assert _pairing_ok(history)
        all_text = json.dumps(history, ensure_ascii=False)
        assert all_text.count("function_call_output") == 3

        third_events = store.events_after(third.run_id)
        trims = [e for e in third_events if e.type == "context_trimmed"]
        assert trims, "old turns should have been dropped from the model view"
        assert any(e.payload["dropped_items"] > 0 for e in trims)
        # The last model call in the third run saw a pruned view, but it was
        # still a complete current turn with both call and result.
        final_call = models[-1].calls[-1]
        filtered_input = final_call.input
        filtered_text = json.dumps(filtered_input, ensure_ascii=False)
        assert "第三轮-" in filtered_text
        assert "第一轮-" not in filtered_text
        assert _pairing_ok(filtered_input)
        call_ids = {i["call_id"] for i in filtered_input if i.get("type") == "function_call"}
        output_ids = {
            i["call_id"] for i in filtered_input if i.get("type") == "function_call_output"
        }
        assert call_ids and call_ids == output_ids
    finally:
        await runtime.shutdown()
        store.close()
