"""Second micro example: unit conversion on the exact same runtime and registry."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, Literal

from agents.testing import ModelStep, ScriptedModel
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from pydantic import BaseModel, Field

from miniagent_runtime import (
    AgentRuntime,
    RuntimeSettings,
    Store,
    ToolCallContext,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
)


Unit = Literal["米", "千米", "英里", "英尺"]
ALIASES = {"公里": "千米", "公尺": "米"}
FACTORS_METERS = {
    "米": Decimal("1"),
    "千米": Decimal("1000"),
    "英里": Decimal("1609.344"),
    "英尺": Decimal("0.3048"),
}
QUESTION_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*(千米|公里|米|英里|英尺)\s*"
    r"(?:换算成|转换成|转成|换成|转为|到|->|=>)\s*(千米|公里|米|英里|英尺)"
)


class ConvertArgs(BaseModel):
    value: float
    from_unit: Unit
    to_unit: Unit


def _to_decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


async def convert_units(args: ConvertArgs, ctx: ToolCallContext) -> dict[str, Any]:
    value = Decimal(str(args.value))
    meters = value * FACTORS_METERS[args.from_unit]
    result = meters / FACTORS_METERS[args.to_unit]
    return {
        "kind": "unit_conversion",
        "input": _to_decimal_text(value),
        "from_unit": args.from_unit,
        "to_unit": args.to_unit,
        "result": _to_decimal_text(result),
        "factor_from_unit_to_meter": _to_decimal_text(FACTORS_METERS[args.from_unit]),
        "formula": "result = value × meter_factor(from_unit) ÷ meter_factor(to_unit)",
        "note": "换算系数固定且仅支持米、千米、英里、英尺；没有 Shell 或任意代码执行。",
    }


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDescriptor(
            name="convert_units",
            description="在米、千米、英里、英尺之间做精确单位换算。value 是数值。",
            args_model=ConvertArgs,
            handler=convert_units,
            policy=ToolPolicy(
                read_only=True,
                concurrency_safe=True,
                timeout_seconds=3.0,
                max_retries=0,
                required=True,
            ),
        )
    )
    return registry


def _as_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json")
    return {}


def _final(text: str) -> list[ResponseOutputMessage]:
    return [
        ResponseOutputMessage(
            id="micro-final",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
    ]


def _call(args: ConvertArgs) -> list[ResponseFunctionToolCall]:
    return [
        ResponseFunctionToolCall(
            id="micro-fc-1",
            type="function_call",
            call_id="micro-call-1",
            name="convert_units",
            arguments=args.model_dump_json(),
            status="completed",
        )
    ]


def unit_responder(call: Any) -> list[Any]:
    items = [_as_dict(item) for item in call.input] if isinstance(call.input, list) else []
    last_user_index = None
    for index in range(len(items) - 1, -1, -1):
        if items[index].get("role") == "user":
            last_user_index = index
            break
    if last_user_index is None:
        return _final("请给出要换算的数值与单位，例如：把 5 千米换算成 米。")
    content = items[last_user_index].get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    outputs = [
        _as_dict(item)
        for item in items[last_user_index + 1 :]
        if _as_dict(item).get("type") == "function_call_output"
    ]
    if outputs:
        raw = outputs[-1].get("output")
        try:
            outcome = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            outcome = None
        if isinstance(outcome, dict) and outcome.get("ok"):
            data = outcome.get("data") or {}
            return _final(
                f"{data.get('input')} {data.get('from_unit')} = {data.get('result')} {data.get('to_unit')}。"
                f"换算依据：{data.get('formula')}。"
            )
        return _final("换算失败；没有把缺失结果当作成功，也不会猜测答案。")
    match = QUESTION_RE.search(content)
    if not match:
        return _final("请把问题写成“把 5 千米换算成 米”的形式。只支持米、千米、英里、英尺。")
    value = float(match.group(1))
    from_unit = ALIASES.get(match.group(2), match.group(2))
    to_unit = ALIASES.get(match.group(3), match.group(3))
    if from_unit not in FACTORS_METERS or to_unit not in FACTORS_METERS:
        return _final("目标单位不在固定白名单内，不能换算。")
    return _call(ConvertArgs(value=value, from_unit=from_unit, to_unit=to_unit))


def build_micro_model(max_steps: int = 6) -> ScriptedModel:
    return ScriptedModel([ModelStep.respond(unit_responder) for _ in range(max_steps)])


async def run_micro_example(question: str, *, db_path: Any) -> tuple[Any, list[Any]]:
    store = Store(db_path)
    runtime = AgentRuntime(
        store=store,
        registry=build_registry(),
        model_factory=lambda mode, run_id: build_micro_model(),
        instructions="你是单位换算助手。只能调用 convert_units；数值必须来自工具观察。",
        settings=RuntimeSettings(max_turns=4, total_timeout_seconds=10),
    )
    try:
        record = await runtime.run_now(question, mode="offline", timeout=10)
        events = store.events_after(record.run_id)
        return record, events
    finally:
        await runtime.shutdown()
        store.close()
