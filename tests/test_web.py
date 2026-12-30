from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from miniagent_app.assistant import SalesAssistant
from miniagent_app.web import create_app
from conftest import make_config


TERMINAL = {"succeeded", "failed", "cancelled", "needs_review"}


def _wait(client: TestClient, run_id: str, *, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/api/runs/{run_id}")
        last.raise_for_status()
        if last.json()["run"]["status"] in TERMINAL | {"waiting_approval"}:
            return last.json()
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} did not settle: {last.text if last else None}")


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def _make(tmp_path):
    cfg = make_config(tmp_path)
    assistant = SalesAssistant(cfg)
    app = create_app(assistant=assistant, recover_on_start=True)
    return cfg, assistant, app


def test_home_config_and_assets_are_local_and_modes_are_explicit(tmp_path):
    cfg, assistant, app = _make(tmp_path)
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "MiniAgent" in home.text and "销售数据分析助手" in home.text
        assert "离线脚本" in home.text and "真实模型" in home.text
        assert "/static/app.js" in home.text and "/vendor/plotly.min.js" in home.text
        config = client.get("/api/config").json()
        assert config["default_mode"] == "offline"
        offline = next(m for m in config["modes"] if m["id"] == "offline")
        real = next(m for m in config["modes"] if m["id"] == "real")
        assert offline["available"] is True and offline["label"] == "离线 · 脚本模型"
        assert real["available"] is False and real["verified"] is False
        assert "未验证" in real["note"] and "准确率" in offline["note"]
        assert config["limits"]["max_parallel"] == 2
        assert config["upstream"] == "openai-agents:0.30.0"
        assert "data_version" in config
        js = client.get("/static/app.js")
        assert js.status_code == 200 and "EventSource" in js.text
        plotly = client.get("/vendor/plotly.min.js")
        assert plotly.status_code == 200 and len(plotly.content) > 500_000
        assert client.get("/api/health").json()["status"] == "ok"

    # The lifespan shutdown closed the supplied assistant's store; next test builds fresh ones.


def test_api_run_readonly_replay_and_sse_resume_without_side_effects(tmp_path):
    cfg, assistant, app = _make(tmp_path)
    with TestClient(app) as client:
        created = client.post(
            "/api/runs", json={"question": "按地区统计已支付金额", "mode": "offline"}
        )
        assert created.status_code == 201, created.text
        body = created.json()
        run_id = body["run"]["run_id"]
        assert body["run"]["status"] in {"queued", "running"}
        final = _wait(client, run_id)
        assert final["run"]["status"] == "succeeded"
        assert "836.50" in final["run"]["final_answer"] and "751.80" not in final["run"]["final_answer"]
        events_before = client.get(f"/api/runs/{run_id}/events?after=0").json()["events"]
        assert any(e["type"] == "tool_finished" and e["payload"]["ok"] for e in events_before)
        assert len({e["seq"] for e in events_before}) == len(events_before)
        assert all(e["event_id"] == f"{run_id}:{e['seq']}" for e in events_before)

        # Replay is SELECT-only: event/model/tool counters do not move.
        store_counts_before = assistant.store.event_counts(run_id)
        replay1 = client.get(f"/api/runs/{run_id}/replay")
        assert replay1.status_code == 200
        r1 = replay1.json()
        assert r1["summary"]["read_only"] is True
        assert r1["summary"]["model_call_count"] >= 1
        assert r1["summary"]["tool_call_count"] >= 1
        assert len(r1["events"]) == len(events_before)
        replay2 = client.get(f"/api/runs/{run_id}/replay").json()
        assert replay2["summary"] == r1["summary"]
        assert assistant.store.event_counts(run_id) == store_counts_before

        # Simulate a disconnected page: resume after a last-event seq via SSE.
        cursor = events_before[1]["seq"]
        stream = client.get(f"/api/runs/{run_id}/stream?after={cursor}")
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.text.startswith("retry: 1000")
        sse_events = _parse_sse(stream.text)
        assert sse_events[-1]["type"] == "stream_end"
        got = [e for e in sse_events if e.get("seq")]
        assert got and all(e["seq"] > cursor for e in got)
        assert [e["seq"] for e in got] == sorted(e["seq"] for e in got)
        assert got[-1]["seq"] == events_before[-1]["seq"]
        assert assistant.store.event_counts(run_id) == store_counts_before

        # Header form (browser Last-Event-ID) and query form both work.
        header_resume = client.get(
            f"/api/runs/{run_id}/stream",
            headers={"Last-Event-ID": str(events_before[-2]["seq"])},
        )
        header_events = [e for e in _parse_sse(header_resume.text) if e.get("seq")]
        assert [e["seq"] for e in header_events] == [events_before[-1]["seq"]]
        after_end = client.get(f"/api/runs/{run_id}/events?after={events_before[-1]['seq']}").json()
        assert after_end["events"] == []
        assert assistant.store.event_counts(run_id) == store_counts_before

        # List/session queries expose ids but no user prompt bodies.
        sessions = client.get("/api/sessions").json()["sessions"]
        assert len(sessions) == 1 and sessions[0]["run_count"] == 1
        runs = client.get(f"/api/sessions/{final['run']['session_id']}/runs").json()["runs"]
        assert len(runs) == 1 and runs[0]["run_id"] == run_id
        assert client.get(f"/api/runs/{run_id}/artifact").status_code == 404


def test_http_approval_is_idempotent_and_artifact_download_matches_record(tmp_path):
    cfg, assistant, app = _make(tmp_path)
    with TestClient(app) as client:
        first = client.post("/api/runs", json={"question": "按地区统计已支付金额"}).json()
        sid = first["run"]["session_id"]
        first = _wait(client, first["run"]["run_id"])
        assert first["run"]["status"] == "succeeded"

        created = client.post(
            "/api/runs",
            json={"question": "只看华东并导出报告", "session_id": sid, "mode": "offline"},
        )
        assert created.status_code == 201
        run_id = created.json()["run"]["run_id"]
        waiting = _wait(client, run_id)
        assert waiting["run"]["status"] == "waiting_approval"
        pending = waiting["pending_approval"]
        assert pending is not None
        assert pending["tool_name"] == "export_report"
        assert pending["args_preview"] == {"format": "csv", "metric": "paid_amount", "region": "华东"}
        assert pending["data_version"].startswith("sales-v1-")

        # Before approval the artifact endpoint must not expose anything.
        assert client.get(f"/api/runs/{run_id}/artifact").status_code == 404
        # A wrong mode does not create a run and does not call a model.
        before_count = len(assistant.store.list_runs(limit=100))
        rejected_mode = client.post("/api/runs", json={"question": "hi", "mode": "real"})
        assert rejected_mode.status_code == 409
        assert "没有发起任何模型调用" in rejected_mode.json()["detail"]
        assert len(assistant.store.list_runs(limit=100)) == before_count

        approved = client.post(f"/api/approvals/{pending['approval_id']}/approve")
        assert approved.status_code == 200, approved.text
        assert approved.json()["decision"]["outcome"] == "approved"
        final = _wait(client, run_id)
        assert final["run"]["status"] == "succeeded"
        assert final["run"]["final_answer"] and "CSV 报告已生成" in final["run"]["final_answer"]
        assert len(final["artifacts"]) == 1 and final["artifacts"][0]["status"] == "written"
        assert final["links"]["artifact"] == f"/api/runs/{run_id}/artifact"

        download = client.get(f"/api/runs/{run_id}/artifact")
        assert download.status_code == 200
        assert download.content.startswith("\ufeff".encode("utf-8"))
        assert "地区,已支付金额" in download.content.decode("utf-8-sig")
        assert "华东,836.50,84.70,751.80,5" in download.content.decode("utf-8-sig")

        # Duplicate approval must not run the model/tool again or write a second file.
        duplicate = client.post(f"/api/approvals/{pending['approval_id']}/approve")
        assert duplicate.status_code == 409
        assert "不会重复执行" in duplicate.json()["detail"]
        assert _wait(client, run_id)["run"]["status"] == "succeeded"
        reports = list((cfg.artifact_dir / "reports").glob("*.csv"))
        assert len(reports) == 1
        assert len(assistant.store.list_artifacts(run_id)) == 1
        exports = [
            e
            for e in assistant.store.events_after(run_id)
            if e.type == "tool_started" and e.payload.get("tool") == "export_report"
        ]
        assert len(exports) == 1
        # Replay after approval still never writes or calls anything.
        counts = assistant.store.event_counts(run_id)
        replay = client.get(f"/api/runs/{run_id}/replay").json()
        assert replay["summary"]["approval_requested_count"] == 1
        assert assistant.store.event_counts(run_id) == counts


def test_http_cancel_waiting_run_cancels_approval_without_artifact(tmp_path):
    cfg, assistant, app = _make(tmp_path)
    with TestClient(app) as client:
        first = client.post("/api/runs", json={"question": "按地区统计已支付金额"}).json()
        sid = first["run"]["session_id"]
        _wait(client, first["run"]["run_id"])
        waiting = client.post(
            "/api/runs",
            json={"question": "只看华东并导出报告", "session_id": sid},
        ).json()
        run_id = waiting["run"]["run_id"]
        bundle = _wait(client, run_id)
        assert bundle["run"]["status"] == "waiting_approval"
        approval_id = bundle["pending_approval"]["approval_id"]
        cancelled = client.post(f"/api/runs/{run_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["run"]["status"] == "cancelled"
        assert cancelled.json()["run"]["terminal_reason"] == "cancelled_by_user"
        assert cancelled.json()["pending_approval"] is None
        assert assistant.store.get_approval(approval_id).status.value == "cancelled"
        assert client.get(f"/api/runs/{run_id}/artifact").status_code == 404
        assert not list((cfg.artifact_dir / "reports").glob("*.csv"))

    # Real mode is not verified in this environment.
    config = assistant.mode_info()
    assert next(m for m in config["modes"] if m["id"] == "real")["verified"] is False
