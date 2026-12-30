from __future__ import annotations

from miniagent_app.micro_example import build_registry, run_micro_example


async def test_unit_tool_is_discovered_by_the_same_runtime_without_core_changes(tmp_path):
    registry = build_registry()
    assert registry.names() == ["convert_units"]
    record, events = await run_micro_example(
        "把 5 千米换算成 米", db_path=tmp_path / "micro.sqlite3"
    )
    assert record.status.value == "succeeded"
    assert record.final_answer == "5 千米 = 5000 米。换算依据：result = value × meter_factor(from_unit) ÷ meter_factor(to_unit)。"
    assert record.session_id.startswith("sess-")
    tool_finished = [e for e in events if e.type == "tool_finished"]
    assert len(tool_finished) == 1
    data = tool_finished[0].payload["data"]
    assert data["result"] == "5000"
    assert data["from_unit"] == "千米" and data["to_unit"] == "米"
    assert any(e.type == "model_started" for e in events)


async def test_unit_conversion_uses_exact_decimal_factors(tmp_path):
    record, events = await run_micro_example(
        "把 1 英里换算成 千米", db_path=tmp_path / "micro2.sqlite3"
    )
    assert record.status.value == "succeeded"
    assert "1.609344" in record.final_answer
    data = next(e for e in events if e.type == "tool_finished").payload["data"]
    assert data["result"] == "1.609344"


async def test_unparseable_or_unsupported_unit_gets_clarification_not_a_fake_result(tmp_path):
    record, events = await run_micro_example(
        "把 5 米换算成 苹果", db_path=tmp_path / "micro3.sqlite3"
    )
    assert record.status.value == "succeeded"
    assert "只支持米、千米、英里、英尺" in record.final_answer
    assert not any(e.type.startswith("tool_") for e in events)
