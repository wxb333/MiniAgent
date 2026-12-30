"""Offline scripted policy for the sales assistant.

It only decides which registered tool to request and how to phrase a final
message from actual tool observations. It never supplies SQL results itself.
The official Agents SDK ``ScriptedModel`` executes every tool call through
the same registry, validation, scheduler, and persistence as a real model.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from agents.testing import ModelStep, ScriptedModel
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from .metrics import REGIONS


def _as_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json")
    return {"value": item}


def _message_text(item: Any) -> str:
    data = _as_dict(item)
    content = data.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            part_data = _as_dict(part)
            if isinstance(part_data.get("text"), str):
                parts.append(part_data["text"])
        return "".join(parts)
    return str(content)


def _items(call: Any) -> list[dict[str, Any]]:
    raw = call.input
    if isinstance(raw, str):
        return [{"role": "user", "content": raw}]
    if isinstance(raw, list):
        return [_as_dict(item) for item in raw]
    return []


def _last_user_index(items: list[dict[str, Any]]) -> int | None:
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if item.get("role") == "user" and item.get("type") in (None, "message"):
            return index
    return None


def _collect_calls(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        item_type = item.get("type")
        if item_type == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or "")
            record = {
                "call_id": call_id,
                "name": str(item.get("name") or ""),
                "arguments_raw": item.get("arguments", "{}"),
                "outcome": None,
                "completed": False,
            }
            calls.append(record)
            by_id[call_id] = record
        elif item_type == "function_call_output":
            call_id = str(item.get("call_id") or "")
            record = by_id.get(call_id)
            if record is None:
                continue
            output = item.get("output")
            if isinstance(output, str):
                try:
                    output = json.loads(output)
                except json.JSONDecodeError:
                    output = None
            record["outcome"] = output
            record["completed"] = True
    return calls


def _last_region_metric_before(items: list[dict[str, Any]], end: int) -> str | None:
    last_metric: str | None = None
    for call in _collect_calls(items[:end]):
        outcome = call.get("outcome")
        if call["name"] not in {"region_summary", "export_report"} or not isinstance(outcome, dict):
            continue
        if not outcome.get("ok"):
            continue
        data = outcome.get("data") or {}
        if isinstance(data, dict) and data.get("metric") in {"paid_amount", "refund_amount", "net_sales"}:
            last_metric = data["metric"]
    return last_metric


def _infer_metric(question: str, inherited: str | None = None) -> str | None:
    if any(word in question for word in ("净销售额", "净额", "扣掉退款", "扣除退款", "减去退款")):
        return "net_sales"
    if "退款" in question and not any(word in question for word in ("扣", "减")):
        return "refund_amount"
    if "已支付" in question or "支付金额" in question:
        return "paid_amount"
    if "销售额" in question:
        return "net_sales"
    return inherited


def _infer_region(question: str) -> str | None:
    for region in REGIONS:
        if region in question:
            return region
    return None


def _limit_from(question: str) -> int:
    match = re.search(r"(?:前|top)\s*(\d+)", question, flags=re.IGNORECASE)
    if match:
        return max(1, min(20, int(match.group(1))))
    if any(word in question for word in ("最高", "第一", "冠军", "榜首")):
        return 1
    return 3


def _has_any(question: str, words: tuple[str, ...]) -> bool:
    return any(word in question for word in words)


def _tool_call(name: str, arguments: dict[str, Any]) -> list[ResponseFunctionToolCall]:
    return [
        ResponseFunctionToolCall(
            id=f"fc-{uuid.uuid4().hex[:16]}",
            type="function_call",
            call_id=f"call-{uuid.uuid4().hex}",
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
            status="completed",
        )
    ]


def _final(text: str) -> list[ResponseOutputMessage]:
    return [
        ResponseOutputMessage(
            id=f"msg-{uuid.uuid4().hex[:16]}",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
    ]


def _failure_text(outcome: dict[str, Any]) -> str:
    error = outcome.get("error") or {}
    message = error.get("message") or "工具执行失败"
    return f"本次执行未完成：{message}。任务状态会按失败处理，不会把缺失结果当作成功。"


def _region_answer(data: dict[str, Any]) -> str:
    rows = data.get("rows") or []
    metric = data.get("metric", "paid_amount")
    label = data.get("metric_label", "已支付金额")
    field = {
        "paid_amount": "paid_amount",
        "refund_amount": "refund_amount",
        "net_sales": "net_sales",
    }.get(metric, "paid_amount")
    selected_region = (data.get("filters") or {}).get("region")
    scope = f"只看{selected_region}" if selected_region else "全部地区"
    if not rows:
        return (
            f"{scope}没有符合条件的结果（{label}，0 行，数据版本 {data.get('data_version')}）。"
            "空结果不是 0 元销售；没有可展示的记录。"
        )
    lines = []
    for index, row in enumerate(rows, 1):
        lines.append(f"{index}. {row['region']}：{row[field]} 元")
    return (
        f"{scope}，按{label}统计（单位：元，数据版本 {data.get('data_version')}）：\n"
        + "\n".join(lines)
        + "\n口径："
        + (data.get("definitions") or {}).get(metric, {}).get("definition", label)
    )


def _product_answer(data: dict[str, Any]) -> str:
    rows = data.get("rows") or []
    if not rows:
        return (
            f"筛选范围内没有可用于商品排名的已支付订单（数据版本 {data.get('data_version')}）。"
            "这是空结果，不会补造商品。"
        )
    metric = data.get("metric")
    lines: list[str] = []
    for row in rows:
        if metric == "quantity":
            value = f"{row['quantity']} 件"
        else:
            value = f"{row['net_sales']} 元"
        lines.append(f"{row['rank']}. {row['product_name']}（{row['product_id']}）：{value}")
    scope = (data.get("filters") or {}).get("region") or "全部地区"
    return (
        f"{scope} · {data.get('metric_label')} 商品排名（数据版本 {data.get('data_version')}）：\n"
        + "\n".join(lines)
        + f"\n排序规则：{data.get('tie_breaker')}。退款按订单先聚合再关联，不会重复冲减销售额。"
    )


def _chart_answer(data: dict[str, Any]) -> str:
    rows = data.get("rows") or []
    if not rows:
        return (
            f"筛选范围内没有可绘制数据（{data.get('metric_label')}，数据版本 {data.get('data_version')}）。"
            "页面不会展示伪造图表。"
        )
    metric = data.get("metric", "net_sales")
    values = sorted(rows, key=lambda row: int(row.get(f"{metric}_cents", 0)), reverse=True)
    top = values[0]
    return (
        f"{data.get('metric_label')}柱状图已生成，共 {len(rows)} 个地区；"
        f"最高为 {top['region']}：{top.get(metric)} 元（数据版本 {data.get('data_version')}）。"
        "图表与地区汇总行来自同一份结果。"
    )


def _schema_answer(data: dict[str, Any]) -> str:
    counts = data.get("row_counts") or {}
    statuses = data.get("order_status_counts") or {}
    metric_count = len(data.get("metric_definitions") or {})
    return (
        f"本地数据包含 orders {counts.get('orders', 0)} 行、refunds {counts.get('refunds', 0)} 行；"
        f"订单状态分布为 {json.dumps(statuses, ensure_ascii=False)}；共定义 {metric_count} 个业务指标。"
        f"当前数据版本：{data.get('data_version')}。金额以整数分保存，只有 paid 订单计入已支付金额。"
    )


def _metrics_answer(data: dict[str, Any]) -> str:
    metrics = data.get("metrics") or {}
    lines: list[str] = []
    for key, value in metrics.items():
        lines.append(f"- {value.get('label', key)}（{key}）：{value.get('definition', '')}")
    return "指标口径（来自受控本地 MCP 工具；数据版本 " + str(data.get("data_version")) + "）：\n" + (
        "\n".join(lines) if lines else "没有返回定义。"
    )


def _batch_answer(data: dict[str, Any]) -> str:
    results = data.get("results") or []
    lines: list[str] = []
    missing = 0
    for index, sub in enumerate(results, 1):
        if not sub.get("ok"):
            missing += 1
            lines.append(f"{index}. 缺失：{sub.get('tool')} 失败（{((sub.get('error') or {}).get('type'))}）")
            continue
        sub_data = sub.get("data") or {}
        rows = sub_data.get("rows") or []
        metric = sub_data.get("metric", "net_sales")
        label = sub_data.get("metric_label", metric)
        if not rows:
            lines.append(f"{index}. {label}：空结果")
            continue
        row = rows[0]
        lines.append(
            f"{index}. {row['region']} · {label}：{row.get(metric)} 元"
        )
    return (
        f"只读批量分析完成：实际峰值并发 {data.get('peak_active')}（上限 {data.get('max_concurrency')}），"
        f"完成 {len(results) - missing} 项，缺失 {missing} 项。\n"
        + "\n".join(lines)
    )


def _export_answer(data: dict[str, Any]) -> str:
    scope = (data.get("filters") or {}).get("region") or "全部地区"
    return (
        f"人工审批已通过，CSV 报告已生成：{data.get('path')}（{data.get('size_bytes')} 字节）。"
        f"\n范围：{scope} · {data.get('metric_label')}；共 {data.get('row_count')} 行；"
        f"数据版本 {data.get('data_version')}；内容 SHA-256：{data.get('content_sha256')}。"
    )


def offline_responder(call: Any) -> list[Any]:
    """A small deterministic policy, not a language model."""
    items = _items(call)
    user_index = _last_user_index(items)
    if user_index is None:
        return _final("没有找到用户问题。请直接输入销售数据分析问题。")
    question = _message_text(items[user_index]).strip()
    inherited_metric = _last_region_metric_before(items, user_index)
    current_turn = items[user_index + 1 :]
    calls = _collect_calls(current_turn)
    completed = [call_record for call_record in calls if call_record["completed"]]

    export_intent = _has_any(question, ("导出", "报告"))
    batch_intent = _has_any(question, ("并行", "并发")) or (
        "分别" in question and any(region in question for region in REGIONS)
    )
    schema_intent = _has_any(question, ("数据结构", "表结构", "字段", "有哪些表", "数据字典"))
    metric_def_intent = _has_any(question, ("指标定义", "口径", "指标口径")) and not export_intent
    chart_intent = _has_any(question, ("图表", "柱状图", "可视化", "画个图", "画一张图", "画图"))
    product_intent = _has_any(question, ("商品", "产品")) and _has_any(
        question, ("销量", "排名", "排行", "最高", "榜", "销售额", "前")
    )

    if not completed:
        if schema_intent:
            return _tool_call("get_data_schema", {"section": "all"})
        if metric_def_intent:
            metric = _infer_metric(question)
            args = {"metric": metric} if metric in {"paid_amount", "refund_amount", "net_sales", "quantity"} else {}
            return _tool_call("get_metric_definition", args)
        if batch_intent:
            metric = _infer_metric(question)
            if metric is None:
                return _final(
                    "要并行比较哪个指标？请明确选择：已支付金额、退款金额或净销售额；"
                    "商品销量目前不参与地区净额比较。"
                )
            tasks = [
                {
                    "tool": "region_summary",
                    "arguments": {"metric": metric, "region": region, "sort_by": "region"},
                }
                for region in REGIONS
            ]
            return _tool_call("analyze_batch", {"tasks": tasks})
        if chart_intent:
            metric = _infer_metric(question, inherited_metric)
            if metric is None:
                return _final("要画哪个指标？请明确：已支付金额、退款金额或净销售额。")
            return _tool_call(
                "build_chart", {"metric": metric, "region": _infer_region(question)}
            )
        if product_intent:
            metric = "quantity" if "销量" in question else "net_sales"
            return _tool_call(
                "product_rank",
                {
                    "metric": metric,
                    "limit": _limit_from(question),
                    "region": _infer_region(question),
                },
            )
        # Region summary first for both normal analysis and export. This also
        # makes the export preview come from the same query result.
        metric = _infer_metric(question, inherited_metric)
        if metric is None:
            return _final(
                "需要先确认口径：按地区看的是「已支付金额」「退款金额」，还是扣除退款后的「净销售额」？"
                "请明确指标，我再调用工具。"
            )
        sort_by = (
            "value"
            if _has_any(question, ("排名", "排行", "排序", "最高", "最高", "前"))
            else "region"
        )
        return _tool_call(
            "region_summary",
            {"metric": metric, "region": _infer_region(question), "sort_by": sort_by},
        )

    last = completed[-1]
    outcome = last.get("outcome")
    name = last.get("name")
    if not isinstance(outcome, dict):
        return _final("工具观察记录无法解析，任务不能视为成功。")
    if not outcome.get("ok"):
        return _final(_failure_text(outcome))
    data = outcome.get("data")
    if not isinstance(data, dict):
        return _final("工具没有返回结构化结果，任务不能视为成功。")

    if name == "region_summary" and export_intent:
        return _tool_call(
            "export_report",
            {
                "metric": data.get("metric", "net_sales"),
                "region": (data.get("filters") or {}).get("region"),
                "format": "csv",
            },
        )
    if name == "region_summary":
        return _final(_region_answer(data))
    if name == "product_rank":
        return _final(_product_answer(data))
    if name == "build_chart":
        return _final(_chart_answer(data))
    if name == "get_data_schema":
        return _final(_schema_answer(data))
    if name == "get_metric_definition":
        return _final(_metrics_answer(data))
    if name == "analyze_batch":
        return _final(_batch_answer(data))
    if name == "export_report":
        return _final(_export_answer(data))
    return _final("已完成一次工具调用，但该工具没有对应的离线回答模板。")


def build_offline_model(max_steps: int = 16) -> ScriptedModel:
    """Fresh ScriptedModel per run/resume."""
    return ScriptedModel([ModelStep.respond(offline_responder) for _ in range(max_steps)])
