"""FastAPI + SSE + a no-build Chinese interface for MiniAgent."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from miniagent_runtime.errors import ApprovalConflictError

from .assistant import AppConfig, SalesAssistant


class CreateRunRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=100)
    mode: str | None = None


def _terminal(status: str) -> bool:
    return status in {"succeeded", "failed", "cancelled", "needs_review"}


def _with_links(bundle: dict[str, Any]) -> dict[str, Any]:
    run_id = bundle["run"]["run_id"]
    bundle["links"] = {
        "self": f"/api/runs/{run_id}",
        "stream": f"/api/runs/{run_id}/stream",
        "events": f"/api/runs/{run_id}/events",
        "replay": f"/api/runs/{run_id}/replay",
        "cancel": f"/api/runs/{run_id}/cancel",
    }
    if any(item.get("status") == "written" for item in bundle.get("artifacts", [])):
        bundle["links"]["artifact"] = f"/api/runs/{run_id}/artifact"
    return bundle


def create_app(
    config: AppConfig | None = None,
    *,
    assistant: SalesAssistant | None = None,
    recover_on_start: bool = True,
) -> FastAPI:
    web_dir = Path(__file__).resolve().parent

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        instance = assistant or SalesAssistant(config or AppConfig.from_env())
        app.state.assistant = instance
        if recover_on_start:
            instance.runtime.recover_interrupted_runs()
        if instance.mcp_client is not None:
            # A slow/unavailable optional metric source must not stop the page.
            await instance.probe_mcp()
        try:
            yield
        finally:
            await instance.shutdown()

    app = FastAPI(
        title="MiniAgent · 销售数据分析助手",
        version="0.1.0",
        description="轻量智能体执行框架的本地演示。所有金额来自合成数据和真实工具执行。",
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=str(web_dir / "static")), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> FileResponse:
        return FileResponse(
            web_dir / "templates" / "index.html",
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        # Avoid a noisy 404 in the browser console; the tiny inline SVG has no
        # external assets and no user data.
        return Response(
            content=(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                '<rect width="64" height="64" rx="16" fill="#3056d3"/>'
                '<path d="M16 44V20l16 14 16-14v24" fill="none" stroke="#fff" '
                'stroke-width="6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            ),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/vendor/plotly.min.js")
    async def plotly_js() -> Response:
        from plotly.offline import get_plotlyjs

        return Response(
            content=get_plotlyjs(),
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        inst: SalesAssistant = app.state.assistant
        return {
            "status": "ok",
            "runtime": "miniagent_runtime",
            "upstream": inst.runtime.upstream_version,
            "db": "sqlite",
            "data_version": inst.analytics.data_version,
        }

    @app.get("/api/config")
    async def api_config() -> dict[str, Any]:
        return app.state.assistant.mode_info()

    def _inst() -> SalesAssistant:
        return app.state.assistant

    @app.get("/api/sessions")
    async def list_sessions(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
        return {"sessions": _inst().store.list_sessions(limit=limit)}

    @app.get("/api/sessions/{session_id}/runs")
    async def list_session_runs(
        session_id: str, limit: int = Query(default=50, ge=1, le=100)
    ) -> dict[str, Any]:
        runs = _inst().store.list_runs(session_id=session_id, limit=limit)
        return {"session_id": session_id, "runs": [run.model_dump(mode="json") for run in runs]}

    @app.get("/api/runs")
    async def list_runs(
        session_id: str | None = None, limit: int = Query(default=30, ge=1, le=100)
    ) -> dict[str, Any]:
        runs = _inst().store.list_runs(session_id=session_id, limit=limit)
        return {"runs": [run.model_dump(mode="json") for run in runs]}

    @app.post("/api/runs", status_code=201)
    async def create_run(payload: CreateRunRequest) -> dict[str, Any]:
        inst = _inst()
        mode = payload.mode or inst.config.default_mode
        if mode not in {"offline", "real"}:
            raise HTTPException(status_code=422, detail="mode 只能是 offline 或 real")
        if mode == "real" and not inst.config.real_configured:
            raise HTTPException(
                status_code=409,
                detail="真实模型未配置：请设置 OPENAI_API_KEY 与 OPENAI_MODEL；本次没有发起任何模型调用。",
            )
        try:
            record = await inst.runtime.create_run(
                payload.question,
                session_id=payload.session_id,
                mode=mode,
                start=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _with_links(inst.runtime.get_run_bundle(record.run_id))

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        try:
            return _with_links(_inst().runtime.get_run_bundle(run_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc

    @app.get("/api/runs/{run_id}/events")
    async def get_events(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=1000, ge=1, le=2000),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> dict[str, Any]:
        inst = _inst()
        record = inst.store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        cursor = after
        if last_event_id:
            try:
                cursor = max(cursor, int(last_event_id))
            except ValueError:
                pass
        events = inst.store.events_after(run_id, cursor, limit)
        return {
            "run_id": run_id,
            "after": cursor,
            "events": [event.model_dump(mode="json") for event in events],
            "last_seq": events[-1].seq if events else cursor,
            "terminal": _terminal(record.status.value),
        }

    @app.get("/api/runs/{run_id}/stream")
    async def stream_events(
        run_id: str,
        request: Request,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        inst = _inst()
        record = inst.store.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        cursor = after
        if last_event_id:
            try:
                cursor = max(cursor, int(last_event_id))
            except ValueError:
                pass

        async def event_stream() -> AsyncIterator[str]:
            nonlocal cursor
            yield "retry: 1000\n\n"
            while True:
                if await request.is_disconnected():
                    return
                events = inst.store.events_after(run_id, cursor, 200)
                for event in events:
                    cursor = event.seq
                    data = event.model_dump(mode="json")
                    yield f"id: {event.seq}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                current = inst.store.get_run(run_id)
                if current is None:
                    return
                if _terminal(current.status.value) and not events:
                    yield 'data: {"type":"stream_end","run_id":"' + run_id + '"}\n\n'
                    return
                await asyncio.sleep(0.15)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/runs/{run_id}/replay")
    async def replay_run(run_id: str) -> dict[str, Any]:
        """Read-only: only SELECTs from SQLite. Never calls a model or tool."""
        inst = _inst()
        try:
            bundle = _with_links(inst.runtime.get_run_bundle(run_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc
        events = inst.store.events_after(run_id, 0, 2000)
        counts = Counter(event.type for event in events)
        bundle["events"] = [event.model_dump(mode="json") for event in events]
        bundle["summary"] = {
            "event_count": len(events),
            "model_call_count": counts.get("model_started", 0),
            "tool_call_count": counts.get("tool_started", 0),
            "tool_finished_count": counts.get("tool_finished", 0),
            "approval_requested_count": counts.get("approval_requested", 0),
            "read_only": True,
        }
        return bundle

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, Any]:
        inst = _inst()
        try:
            await inst.runtime.cancel_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc
        return _with_links(inst.runtime.get_run_bundle(run_id))

    async def decide(approval_id: str, decision: str) -> dict[str, Any]:
        inst = _inst()
        try:
            claim = await inst.runtime.decide_approval(approval_id, decision)
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        bundle = _with_links(inst.runtime.get_run_bundle(claim.run_id))
        bundle["decision"] = claim.model_dump(mode="json")
        if claim.outcome == "stale":
            raise HTTPException(
                status_code=409,
                detail={
                    "message": claim.message,
                    "outcome": claim.outcome,
                    "run": bundle,
                },
            )
        return bundle

    @app.post("/api/approvals/{approval_id}/approve")
    async def approve(approval_id: str) -> dict[str, Any]:
        return await decide(approval_id, "approve")

    @app.post("/api/approvals/{approval_id}/reject")
    async def reject(approval_id: str) -> dict[str, Any]:
        return await decide(approval_id, "reject")

    @app.get("/api/runs/{run_id}/artifact")
    async def artifact(run_id: str) -> FileResponse:
        inst = _inst()
        artifacts = [
            item
            for item in inst.store.list_artifacts(run_id)
            if item.status == "written"
        ]
        if not artifacts:
            raise HTTPException(status_code=404, detail="该任务没有可下载的已生成报告")
        item = artifacts[-1]
        root = inst.config.artifact_dir.resolve()
        path = (root / item.path).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="产物路径非法") from exc
        if not path.is_file():
            raise HTTPException(status_code=409, detail="报告记录存在但文件缺失，请核查")
        return FileResponse(
            path,
            media_type="text/csv; charset=utf-8",
            filename=f"MiniAgent-销售地区报告.csv",
        )

    return app
