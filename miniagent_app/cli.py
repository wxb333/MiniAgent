"""Command line entry points for the MiniAgent sales assistant."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from .assistant import AppConfig, SalesAssistant


def _print_run(record: Any) -> None:
    print(f"status={record.status.value} run_id={record.run_id} session_id={record.session_id}")
    if record.final_answer:
        print(record.final_answer)
    if record.terminal_reason:
        print(f"terminal_reason={record.terminal_reason}")
    if record.error:
        print("error=" + json.dumps(record.error, ensure_ascii=False))


async def _wait_one(assistant: SalesAssistant, question: str, session_id: str | None) -> Any:
    record = await assistant.runtime.create_run(question, session_id=session_id, mode="offline")
    record = await assistant.runtime.wait_for_run(record.run_id, timeout=60)
    _print_run(record)
    return record


def _safe_demo_dir(config: AppConfig) -> Path:
    demo_dir = (config.project_root / "var" / "demo").resolve()
    expected_parent = (config.project_root / "var").resolve()
    if demo_dir.name != "demo" or demo_dir.parent != expected_parent:
        raise RuntimeError("拒绝清理非 var/demo 路径")
    return demo_dir


def _banner(text: str) -> None:
    print("\n" + "═" * 72)
    print(text)
    print("═" * 72)


async def run_demo(*, reset: bool = True) -> int:
    """One-command, offline walkthrough. Never calls a real model or network."""
    base = AppConfig.from_env()
    demo_dir = _safe_demo_dir(base)
    if reset and demo_dir.exists():
        shutil.rmtree(demo_dir)
    cfg = AppConfig(
        project_root=base.project_root,
        data_dir=base.data_dir,
        var_dir=demo_dir,
        default_mode="offline",
        max_turns=base.max_turns,
        total_timeout_seconds=base.total_timeout_seconds,
        duplicate_threshold=base.duplicate_threshold,
        max_parallel=base.max_parallel,
        context_char_budget=base.context_char_budget,
        mcp_enabled=False,
    )
    assistant = SalesAssistant(cfg)
    assistant.runtime.recover_interrupted_runs()
    try:
        _banner("01 / 只读并发：三个地区，两个并发槽位")
        batch = await _wait_one(
            assistant, "并行核对华东、华北、华南的净销售额", None
        )
        events = assistant.store.events_after(batch.run_id)
        peak = max(
            [int(e.payload.get("peak", 0)) for e in events if e.type == "scheduler_active_changed"]
            or [0]
        )
        print(f"实际峰值并发={peak}（配置上限={assistant.config.max_parallel}），结果按调用 ID 对应。")

        _banner("02 / 多轮分析：从已支付金额到扣除退款后的净额排名")
        first = await _wait_one(assistant, "按地区统计已支付金额", None)
        session_id = first.session_id
        second = await _wait_one(assistant, "扣掉退款，再按净额排名", session_id)

        _banner("03 / 写操作：暂停并等待人工审批")
        waiting = await _wait_one(assistant, "只看华东并导出报告", session_id)
        if waiting.status.value != "waiting_approval":
            raise RuntimeError(f"演示期望 waiting_approval，实际 {waiting.status.value}")
        bundle = assistant.runtime.get_run_bundle(waiting.run_id)
        approval = bundle["pending_approval"]
        if approval is None:
            raise RuntimeError("没有待审批记录")
        print("拟执行动作=export_report")
        print("参数=" + json.dumps(approval["args_preview"], ensure_ascii=False))
        print(f"绑定数据版本={approval['data_version']}")
        print(f"审批单={approval['approval_id']}")
        print("现在关闭运行时对象并用全新的 SalesAssistant 读取同一个 SQLite 文件（对象级重建）。")
        await assistant.shutdown()
        assistant = SalesAssistant(cfg)
        assistant.runtime.recover_interrupted_runs()

        _banner("04 / 恢复：批准后只重启检查点，不重做前两轮分析")
        before = assistant.store.events_after(waiting.run_id)
        before_analysis = sum(
            1 for e in before if e.type == "tool_finished" and e.payload.get("tool") == "region_summary"
        )
        claim = await assistant.runtime.decide_approval(approval["approval_id"], "approve")
        print("审批结果=" + claim.outcome + "；" + claim.message)
        final = await assistant.runtime.wait_for_run(waiting.run_id, timeout=60)
        _print_run(final)
        after = assistant.store.events_after(waiting.run_id)
        after_analysis = sum(
            1 for e in after if e.type == "tool_finished" and e.payload.get("tool") == "region_summary"
        )
        print(f"审批前后 region_summary 完成次数：{before_analysis} → {after_analysis}（先前分析未重做）")
        artifacts = assistant.store.list_artifacts(waiting.run_id)
        if not artifacts or artifacts[0].status != "written":
            raise RuntimeError("演示导出没有生成已核验产物")
        artifact = artifacts[0]
        print(f"产物={artifact.path}，存在={ (cfg.artifact_dir / artifact.path).is_file() }，字节={artifact.size_bytes}")
        print(f"内容 SHA-256={artifact.content_sha256}")

        _banner("05 / 只读回放：事件计数不增加，不调用模型或工具")
        counts_before = assistant.store.event_counts(waiting.run_id)
        replay_bundle = assistant.runtime.get_run_bundle(waiting.run_id)
        replay_events = assistant.store.events_after(waiting.run_id)
        counts_after = assistant.store.event_counts(waiting.run_id)
        if counts_before != counts_after:
            raise RuntimeError("回放意外改变了事件计数")
        print(
            f"回放读取 {len(replay_events)} 条事件；model_started={counts_after.get('model_started', 0)}，"
            f"tool_started={counts_after.get('tool_started', 0)}，事件计数前后完全一致。"
        )
        print("只读回放产物键：" + ",".join(sorted(replay_bundle.keys())))

        _banner("演示完成")
        print(f"数据库：{cfg.db_path}")
        print(f"导出目录：{cfg.artifact_dir}")
        print("说明：本演示用新的 SalesAssistant 对象模拟重启；真正 OS 进程 A→B 的验收在 pytest 中。")
        print("下一步：运行 `python -m pytest`，或 `python -m miniagent_app serve` 打开中文页面。")
        return 0
    finally:
        try:
            await assistant.shutdown()
        except Exception:
            pass


async def _ask(args: argparse.Namespace) -> int:
    cfg = AppConfig.from_env()
    assistant = SalesAssistant(cfg)
    assistant.runtime.recover_interrupted_runs()
    try:
        record = await assistant.runtime.create_run(
            args.question, session_id=args.session_id, mode=args.mode
        )
        record = await assistant.runtime.wait_for_run(record.run_id, timeout=args.timeout)
        _print_run(record)
        if record.status.value == "waiting_approval" and args.approve:
            approval = assistant.store.get_pending_approval(record.run_id)
            if approval is not None:
                print("审批参数：" + json.dumps(approval.args_preview, ensure_ascii=False))
                claim = await assistant.runtime.decide_approval(approval.approval_id, "approve")
                print("审批：" + claim.message)
                record = await assistant.runtime.wait_for_run(record.run_id, timeout=args.timeout)
                _print_run(record)
        if record.status.value == "waiting_approval" and not args.approve:
            approval = assistant.store.get_pending_approval(record.run_id)
            if approval is not None:
                print("等待审批：" + approval.approval_id)
        return 0 if record.status.value == "succeeded" else 1
    finally:
        await assistant.shutdown()


async def _approve(args: argparse.Namespace) -> int:
    cfg = AppConfig.from_env()
    assistant = SalesAssistant(cfg)
    try:
        decision = "reject" if args.reject else "approve"
        claim = await assistant.runtime.decide_approval(
            args.approval_id, decision, decided_by="cli_user"
        )
        print(claim.message)
        if claim.outcome == "approved":
            record = await assistant.runtime.wait_for_run(claim.run_id, timeout=args.timeout)
            _print_run(record)
            return 0 if record.status.value == "succeeded" else 1
        record = assistant.store.get_run(claim.run_id)
        if record:
            _print_run(record)
        return 0
    finally:
        await assistant.shutdown()


async def _mcp_check(_: argparse.Namespace) -> int:
    from .mcp_client import build_project_mcp_client

    client = build_project_mcp_client()
    tools = await client.discover()
    print("discovered=" + json.dumps(tools, ensure_ascii=False))
    result = await client.call_tool("get_metric_definition", {"metric": "net_sales"})
    print("call=" + json.dumps(result, ensure_ascii=False))
    return 0


async def _micro_demo(args: argparse.Namespace) -> int:
    from .micro_example import run_micro_example

    config = AppConfig.from_env()
    config.var_dir.mkdir(parents=True, exist_ok=True)
    record, events = await run_micro_example(
        args.question, db_path=config.var_dir / "micro.sqlite3"
    )
    _print_run(record)
    print("工具事件：" + ", ".join(e.type for e in events if e.type.startswith("tool_")))
    return 0 if record.status.value == "succeeded" else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="miniagent-sales",
        description="MiniAgent 销售数据分析助手 / 轻量智能体执行框架",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="启动本地中文 Web 界面（仅 127.0.0.1）")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    ask = sub.add_parser("ask", help="在终端运行一个离线/真实模型任务")
    ask.add_argument("question")
    ask.add_argument("--session-id", default=None)
    ask.add_argument("--mode", choices=["offline", "real"], default="offline")
    ask.add_argument("--approve", action="store_true", help="若暂停等待审批则立即批准（演示用）")
    ask.add_argument("--timeout", type=float, default=60)

    approve = sub.add_parser("approve", help="在新的进程中批准或拒绝待审批任务")
    approve.add_argument("approval_id")
    approve.add_argument("--reject", action="store_true")
    approve.add_argument("--timeout", type=float, default=60)

    demo = sub.add_parser("demo", help="一键离线演示：并发、多轮、审批、恢复、导出、回放")
    demo.add_argument("--no-reset", action="store_true", help="保留 var/demo 的旧演示数据")

    sub.add_parser("mcp-check", help="启动受控本地 MCP stdio 子进程，发现并调用工具")
    sub.add_parser("mcp-server", help="作为 MCP stdio 服务运行（一般不需要手动启动）")

    micro = sub.add_parser("micro-demo", help="第二个微型示例：注册单位换算工具，不改核心")
    micro.add_argument("question", nargs="?", default="把 5 千米换算成 米")

    args = parser.parse_args(argv)
    if args.command == "serve":
        if args.host not in {"127.0.0.1", "localhost", "::1"}:
            parser.error("服务只允许绑定回环地址；不会公开部署。")
        import uvicorn

        from .web import create_app

        uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")
        return
    if args.command == "mcp-server":
        from .mcp_server import build_server

        build_server().run(transport="stdio")
        return
    try:
        if args.command == "demo":
            code = asyncio.run(run_demo(reset=not args.no_reset))
        elif args.command == "ask":
            code = asyncio.run(_ask(args))
        elif args.command == "approve":
            code = asyncio.run(_approve(args))
        elif args.command == "mcp-check":
            code = asyncio.run(_mcp_check(args))
        elif args.command == "micro-demo":
            code = asyncio.run(_micro_demo(args))
        else:
            parser.error("未知命令")
            return
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        code = 130
    except Exception as exc:  # CLI boundary: safe message, no secrets
        print(f"错误：{type(exc).__name__}: {str(exc)[:500]}", file=sys.stderr)
        code = 1
    raise SystemExit(code)
