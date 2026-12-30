"""Headless Chrome/CDP walkthrough of the real local MiniAgent page.

This is a development verification helper (not part of the package). It starts
an isolated headless Chrome profile, clicks the real DOM controls through
Chrome DevTools Protocol, checks key interactions, and writes screenshots.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from websockets.sync.client import connect


ROOT = Path(__file__).resolve().parent.parent
BASE_URL = "http://127.0.0.1:8765"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
ASSETS = ROOT / "docs" / "assets"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws = connect(ws_url, max_size=64 * 1024 * 1024, open_timeout=10, legacy=True)
        self.next_id = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self.next_id += 1
        current = self.next_id
        self.ws.send(json.dumps({"id": current, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = json.loads(self.ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            if message.get("id") == current:
                if "error" in message:
                    raise RuntimeError(f"CDP {method}: {message['error']}")
                return message.get("result", {})
            self.events.append(message)
        raise TimeoutError(f"CDP {method} timed out")

    def js(self, expression: str):
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
                "userGesture": True,
            },
        )
        if result.get("exceptionDetails"):
            raise RuntimeError(f"JS exception: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def wait_js(self, expression: str, description: str, timeout: float = 25.0) -> None:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = self.js(expression)
                if last:
                    return
            except RuntimeError:
                pass
            time.sleep(0.12)
        errors = [
            event
            for event in self.events
            if event.get("method") == "Runtime.exceptionThrown"
        ]
        raise AssertionError(f"timed out waiting for {description}; last={last!r}; JS errors={errors[-2:]}")

    def screenshot(self, target: Path) -> None:
        data = self.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(data["data"]))
        print("SCREENSHOT", target)


def _wait_http(url: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            time.sleep(0.2)
    raise TimeoutError(url)


def _click_example(cdp: CDP, text: str) -> None:
    clicked = cdp.js(
        """(() => {
          const b = [...document.querySelectorAll('.example-btn')]
            .find(x => x.dataset.example === %s);
          if (!b) return false;
          b.click();
          return true;
        })()"""
        % json.dumps(text, ensure_ascii=False)
    )
    assert clicked is True, f"example not found: {text}"


def _wait_new_run(cdp: CDP, old_run_id: str, expected_status: str, timeout: float = 25.0) -> str:
    cdp.wait_js(
        """(() => {
          const rid = (document.getElementById('runIdText') || {}).textContent || '';
          const status = (document.getElementById('statusChip') || {}).textContent || '';
          return rid && rid !== %s && status.trim() === %s;
        })()"""
        % (json.dumps(old_run_id), json.dumps(expected_status, ensure_ascii=False)),
        f"new run with status {expected_status}",
        timeout=timeout,
    )
    return cdp.js("document.getElementById('runIdText').textContent.trim()")


def main() -> int:
    health = _wait_http(BASE_URL + "/api/health", timeout=5)
    if health.get("status") != "ok":
        raise RuntimeError("MiniAgent server is not healthy")

    port = _free_port()
    profile = ROOT / ".tmp" / f"ui-chrome-{port}"
    shutil.rmtree(profile, ignore_errors=True)
    flags = [
        CHROME,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--remote-allow-origins=*",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--window-size=1440,1120",
        "about:blank",
    ]
    log_path = ROOT / ".tmp" / f"ui-chrome-{port}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("wb")
    chrome = subprocess.Popen(
        flags, stdout=log_handle, stderr=subprocess.STDOUT, cwd=str(ROOT)
    )
    cdp: CDP | None = None
    try:
        try:
            _wait_http(f"http://127.0.0.1:{port}/json/version")
        except Exception:
            log_handle.flush()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-2500:]
            print("CHROME_POLL", chrome.poll(), "LOG", tail, file=sys.stderr)
            raise
        targets = _wait_http(f"http://127.0.0.1:{port}/json/list")
        page = next(item for item in targets if item.get("type") == "page")
        cdp = CDP(page["webSocketDebuggerUrl"])
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Log.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": 1440, "height": 1120, "deviceScaleFactor": 1, "mobile": False
        })
        cdp.call("Page.navigate", {"url": BASE_URL + "/"})
        cdp.wait_js(
            "document.readyState === 'complete' && document.querySelectorAll('.example-btn').length >= 8 "
            "&& document.getElementById('modeHint').textContent.includes('当前：')",
            "initial page + config load",
        )
        print("TITLE", cdp.js("document.title"))
        print("MODE", cdp.js("document.getElementById('modeBadge').textContent"))
        print("MODES", cdp.js("[...document.querySelectorAll('.mode-btn')].map(x => x.textContent + ':' + x.disabled)"))
        print("HOME_HAS_HERO", cdp.js("document.querySelector('h1').textContent.includes('每一步都有依据')"))
        initial_layout = cdp.js("[document.documentElement.scrollWidth, window.innerWidth, document.body.scrollHeight]")
        print("HOME_LAYOUT", initial_layout)
        assert initial_layout[0] <= initial_layout[1] + 1, "home has horizontal overflow"
        cdp.screenshot(ASSETS / "ui-home.png")

        # Turn 1: real native tool execution -> table + final answer.
        _click_example(cdp, "按地区统计已支付金额")
        run1 = _wait_new_run(cdp, "—", "已完成")
        cdp.wait_js("document.getElementById('finalAnswer').textContent.includes('836.50')", "first answer")
        cdp.wait_js("document.getElementById('resultsHost').innerText.includes('836.50')", "first table")
        cdp.wait_js("document.querySelectorAll('#timeline .timeline-row').length >= 5", "first timeline")
        print("RUN1", run1, cdp.js("document.getElementById('finalAnswer').textContent.slice(0, 90)"))
        print("SESSION_ID", cdp.js("document.getElementById('sessionIdText').textContent"))

        # Turn 2: same session; metric switches to net sales.
        _click_example(cdp, "扣掉退款，再按净额排名")
        run2 = _wait_new_run(cdp, run1, "已完成")
        cdp.wait_js("document.getElementById('finalAnswer').textContent.includes('751.80')", "second answer")
        cdp.wait_js("document.getElementById('finalAnswer').textContent.includes('259.45')", "second ranking")
        print("RUN2", run2, cdp.js("document.getElementById('finalAnswer').textContent.slice(0, 90)"))

        # Turn 3: parse -> pause waiting_approval (no file yet), approval card visible.
        _click_example(cdp, "只看华东并导出报告")
        run3 = _wait_new_run(cdp, run2, "等待审批")
        cdp.wait_js("!document.getElementById('approvalHost').hidden", "approval card")
        approval_text = cdp.js("document.getElementById('approvalBody').innerText")
        assert "export_report" in approval_text and "华东" in approval_text and "净销售额" in approval_text
        assert cdp.js("document.querySelectorAll('#approvalBody [data-decision]').length") == 2
        cdp.js("document.getElementById('approvalHost').scrollIntoView({block: 'center'})")
        time.sleep(0.35)
        cdp.screenshot(ASSETS / "ui-approval.png")
        print("APPROVAL", " | ".join(line.strip() for line in approval_text.splitlines() if line.strip())[:280])

        # Reload the page against the same persisted run. This exercises the
        # browser's restore path: localStorage run_id -> replay snapshot ->
        # waiting approval card -> SSE reconnect. It must not execute a model
        # or tool, and it must not lose the pending decision.
        cdp.call("Page.reload", {"ignoreCache": True})
        reload_expr = """(() => {
          return document.readyState === 'complete'
            && document.getElementById('modeHint').textContent.includes('当前：')
            && document.getElementById('statusChip').textContent.trim() === '等待审批'
            && !document.getElementById('approvalHost').hidden
            && document.querySelector('#approvalBody [data-decision=approve]') !== null;
        })()"""
        cdp.wait_js(
            reload_expr,
            "page reload restores the waiting approval from SQLite/localStorage",
        )
        assert cdp.js("document.getElementById('runIdText').textContent.trim()") == run3
        assert cdp.js("document.getElementById('replayTag').hidden") is True
        print("RELOAD_RESTORE", cdp.js("document.getElementById('runIdText').textContent.trim()"))

        # Human approves through the actual button; SSE then resumes the persisted checkpoint.
        cdp.js("document.querySelector('#approvalBody [data-decision=approve]').click()")
        cdp.wait_js(
            "document.getElementById('statusChip').textContent.trim() === '已完成'",
            "resumed run success",
        )
        cdp.wait_js("(document.getElementById('finalAnswer').textContent || '').includes('CSV 报告已生成')", "export answer")
        cdp.wait_js("!!document.querySelector('#resultsHost a.download-btn')", "download button")
        download_href = cdp.js("document.querySelector('#resultsHost a.download-btn').getAttribute('href')")
        assert download_href == f"/api/runs/{run3}/artifact"
        assert cdp.js("document.getElementById('approvalHost').hidden") is True
        cdp.js("document.getElementById('workspace').scrollIntoView({block: 'start'})")
        time.sleep(0.4)
        cdp.screenshot(ASSETS / "ui-result.png")
        print("EXPORT", download_href, cdp.js("document.getElementById('finalAnswer').textContent.slice(0, 130)"))

        # Read-only replay: same trace, no pending action, explicit mode badge.
        cdp.js("document.getElementById('replayBtn').click()")
        cdp.wait_js("!document.getElementById('replayTag').hidden", "replay tag")
        cdp.wait_js("document.getElementById('statusChip').textContent.trim() === '已完成'", "replay status")
        assert cdp.js("document.querySelectorAll('#approvalBody [data-decision]').length") == 0
        assert cdp.js("document.getElementById('replayTag').textContent.includes('未调用模型或工具')")
        print("REPLAY", cdp.js("document.getElementById('replayTag').textContent"))

        # Chart: Plotly rendered locally from the same structured rows.
        _click_example(cdp, "画一张各地区净销售额柱状图")
        run4 = _wait_new_run(cdp, run3, "已完成")
        cdp.wait_js("(document.getElementById('finalAnswer').textContent || '').includes('柱状图已生成')", "chart answer")
        cdp.wait_js("!document.getElementById('chartCard').hidden", "chart card")
        cdp.wait_js("!!document.querySelector('#chart .plotly') && document.querySelectorAll('#chart .barlayer .trace').length > 0", "Plotly bars", timeout=15)
        cdp.js("document.getElementById('workspace').scrollIntoView({block: 'start'})")
        time.sleep(0.5)
        final_layout = cdp.js("[document.documentElement.scrollWidth, window.innerWidth, document.body.scrollHeight]")
        print("DEMO_LAYOUT", final_layout)
        assert final_layout[0] <= final_layout[1] + 1, "workspace has horizontal overflow"
        cdp.screenshot(ASSETS / "ui-demo.png")
        print("CHART", run4, cdp.js("document.querySelectorAll('#chart .barlayer .trace').length"), "bars")

        js_errors = [
            event
            for event in cdp.events
            if event.get("method") == "Runtime.exceptionThrown"
        ]
        log_errors = [
            event
            for event in cdp.events
            if event.get("method") == "Log.entryAdded"
            and event.get("params", {}).get("entry", {}).get("level") == "error"
            and "favicon" not in event.get("params", {}).get("entry", {}).get("text", "")
            and "favicon" not in event.get("params", {}).get("entry", {}).get("url", "")
        ]
        if js_errors or log_errors:
            print("JS_ERRORS", js_errors)
            print("LOG_ERRORS", log_errors)
            raise AssertionError("browser reported JavaScript errors")
        print("UI_SMOKE_OK")
        return 0
    finally:
        if cdp is not None:
            try:
                cdp.call("Browser.close", timeout=3)
            except Exception:
                pass
            try:
                cdp.ws.close()
            except Exception:
                pass
        try:
            chrome.wait(timeout=5)
        except Exception:
            try:
                chrome.kill()
            except Exception:
                pass
        try:
            log_handle.close()
        except Exception:
            pass
        time.sleep(0.5)
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("UI_SMOKE_FAILED", type(exc).__name__, str(exc), file=sys.stderr)
        raise
