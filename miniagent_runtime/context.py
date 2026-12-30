"""Whole-turn context budgeting for the model view only."""

from __future__ import annotations

import json
from typing import Any, Callable

try:  # public SDK type; fallback keeps this helper usable in tiny unit tests
    from agents.run_config import ModelInputData
except Exception:  # pragma: no cover - only for isolated utility import
    ModelInputData = None  # type: ignore[assignment]


def _item_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json")
    return {"value": item}


def _item_chars(item: Any) -> int:
    return len(json.dumps(_item_dict(item), ensure_ascii=False, default=str))


def _is_user_message(item: Any) -> bool:
    data = _item_dict(item)
    return data.get("role") == "user" and data.get("type") in (None, "message")


def trim_model_input(
    items: list[Any], max_chars: int
) -> tuple[list[Any], dict[str, Any]]:
    """Keep recent complete user turns; never cut a tool call from its result.

    The session keeps every original item. This function is only for the
    transient model input view. If even the newest turn exceeds the budget, it
    is still kept whole and the report marks ``over_budget`` rather than
    corrupting a tool-call/result pair.
    """
    if max_chars < 1:
        raise ValueError("max_chars 必须 >= 1")
    original_items = len(items)
    original_chars = sum(_item_chars(item) for item in items)
    if original_chars <= max_chars:
        return list(items), {
            "budget_chars": max_chars,
            "original_items": original_items,
            "kept_items": original_items,
            "original_chars": original_chars,
            "kept_chars": original_chars,
            "dropped_items": 0,
            "dropped_turns": 0,
            "over_budget": False,
            "strategy": "complete_turns_from_recent",
        }

    # System/developer messages are stable policy prefix and are always kept.
    prefix: list[Any] = []
    cursor = 0
    while cursor < len(items):
        data = _item_dict(items[cursor])
        if data.get("role") in {"system", "developer"}:
            prefix.append(items[cursor])
            cursor += 1
        else:
            break

    # A group starts at a user message and ends immediately before the next
    # user message. Assistant tool calls and function_call_output items stay
    # inside that same group.
    groups: list[list[Any]] = []
    current: list[Any] = []
    for item in items[cursor:]:
        if _is_user_message(item) and current:
            groups.append(current)
            current = []
        current.append(item)
    if current:
        groups.append(current)

    prefix_chars = sum(_item_chars(item) for item in prefix)
    chosen: list[list[Any]] = []
    used = prefix_chars
    dropped_turns = 0
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        size = sum(_item_chars(item) for item in group)
        if not chosen:
            chosen.insert(0, group)
            used += size
        elif used + size <= max_chars:
            chosen.insert(0, group)
            used += size
        else:
            dropped_turns = index + 1
            break

    kept = [*prefix, *(item for group in chosen for item in group)]
    return kept, {
        "budget_chars": max_chars,
        "original_items": original_items,
        "kept_items": len(kept),
        "original_chars": original_chars,
        "kept_chars": used,
        "dropped_items": original_items - len(kept),
        "dropped_turns": dropped_turns,
        "over_budget": used > max_chars,
        "strategy": "complete_turns_from_recent",
    }


def trim_model_input_data(data: Any, max_chars: int) -> tuple[Any, dict[str, Any]]:
    """SDK ``ModelInputData`` adapter, returning a new object and a report."""
    model_data = getattr(data, "model_data", data)
    trimmed, report = trim_model_input(list(model_data.input), max_chars)
    if ModelInputData is not None and isinstance(model_data, ModelInputData):
        return (
            ModelInputData(input=trimmed, instructions=model_data.instructions),
            report,
        )
    return trimmed, report


class BudgetingInputFilter:
    """A RunConfig.call_model_input_filter that never mutates session records."""

    def __init__(
        self,
        max_chars: int,
        on_report: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.max_chars = max_chars
        self.on_report = on_report
        self.last_report: dict[str, Any] | None = None

    def __call__(self, data: Any) -> Any:
        trimmed, report = trim_model_input_data(data, self.max_chars)
        self.last_report = report
        if self.on_report and (report["dropped_items"] or report["over_budget"]):
            self.on_report(report)
        return trimmed
