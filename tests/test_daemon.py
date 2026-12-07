"""Offline tests for the experimental daemon transport bridge."""
from __future__ import annotations

import asyncio
import json
import threading

from pathlib import Path

from freehand_acp.daemon import (DaemonClient, DaemonRun, DaemonError, daemon_mode, normalize,
                                 trust_mode)


def test_normalize_controller_events() -> None:
    assert normalize({"type": "text", "delta": "hi"}) == {"type": "text", "delta": "hi"}
    assert normalize({"type": "reasoning", "delta": "thinking"}) == {"type": "reasoning", "delta": "thinking"}
    started = normalize({"type": "tool_start", "name": "bash", "args": {"command": "echo hi"}})
    assert started == {"type": "tool_start", "name": "bash", "args": {"command": "echo hi"}}
    ended = normalize({"type": "tool_end", "name": "bash", "output": "hi", "ok": True, "status": 0})
    assert ended is not None and ended["result"] == "hi\n[exit 0, 0.0s]"
    failed = normalize({"type": "tool_end", "name": "bash", "output": "boom", "ok": False, "status": 1})
    assert failed is not None and failed["result"].endswith("[exit 1, 0.0s]")
    result = normalize({"type": "turn_end", "status": "done", "summary": "ok"})
    assert result == {"type": "result", "status": "done", "summary": "ok"}
    assert normalize({"type": "hello", "state": {}}) is None


def test_create_session_archives_it(monkeypatch) -> None:
    calls = []

    def fake_request(self, method, path, data=None, *, stream=False):
        calls.append((method, path, data))
        if path == "/api/sessions":
            return {"id": "sid-1"}
        return {"state": {"archived": True}}

    monkeypatch.setattr(DaemonClient, "request", fake_request)
    assert DaemonClient("/tmp").create_session("/tmp") == "sid-1"
    assert calls == [
        ("POST", "/api/sessions", {"cwd": str(Path("/tmp").resolve())}),
        ("POST", "/api/sessions/sid-1/flag", {"name": "archived", "on": True}),
    ]


def test_create_session_survives_archive_failure(monkeypatch) -> None:
    def fake_request(self, method, path, data=None, *, stream=False):
        if path == "/api/sessions":
            return {"id": "sid-1"}
        raise DaemonError("archive failed")

    monkeypatch.setattr(DaemonClient, "request", fake_request)
    assert DaemonClient("/tmp").create_session("/tmp") == "sid-1"


def test_daemon_run_reads_sse_and_finishes_on_turn_end(monkeypatch) -> None:
    events = [
        {"type": "text", "delta": "Hello"},
        {"type": "turn_end", "status": "done", "summary": "Hello"},
    ]
    raw = "".join(
        f"id: {i}\ndata: {json.dumps(e)}\n\n" for i, e in enumerate(events, 1)
    )
    second = iter(line.encode("utf-8") for line in raw.splitlines(keepends=True))
    sent: list[str] = []

    class Resp:
        def __iter__(self):
            return self

        def __next__(self):
            return next(second)

        def close(self) -> None:
            pass

    def fake_events(self, sid):
        assert sid == "sid-1"
        ready = threading.Event()
        ready.set()
        return Resp()

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: sent.append((text, images)))

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "Say hello")
        await run.start()
        return [event async for event in run.events()], await run.wait(), sent

    got, rc, sent = asyncio.run(go())
    assert rc == 0
    assert sent == [("Say hello", [])]
    assert [e["type"] for e in got] == ["text", "turn_end"]


def test_daemon_run_cancel_ends_events_without_waiting_for_reader(monkeypatch) -> None:
    closed = threading.Event()
    interrupted: list[str] = []

    class Resp:
        def __iter__(self):
            return self

        def __next__(self):
            closed.wait(2)
            return b"data: " + json.dumps({"type": "text", "delta": "late"}).encode() + b"\n\n"

        def close(self) -> None:
            pass

    monkeypatch.setattr(DaemonClient, "events", lambda self, sid: Resp())
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: None)
    monkeypatch.setattr(DaemonClient, "interrupt", lambda self, sid: interrupted.append(sid))

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "Say hello")
        await run.start()
        events = asyncio.create_task(collect(run))
        await asyncio.sleep(0.05)
        await run.cancel()
        return await asyncio.wait_for(events, 2)

    got = asyncio.run(go())
    assert got == []
    assert interrupted == ["sid-1"]


async def collect(run: DaemonRun) -> list[dict]:
    return [event async for event in run.events()]


def test_daemon_mode_defaults_on_and_headless_can_opt_out(monkeypatch) -> None:
    monkeypatch.delenv("FREEHAND_ACP_MODE", raising=False)
    assert daemon_mode() is True
    monkeypatch.setenv("FREEHAND_ACP_MODE", "headless")
    assert daemon_mode() is False
    monkeypatch.setenv("FREEHAND_ACP_MODE", "daemon")
    assert daemon_mode() is True


def test_trust_mode_defaults_to_session_untrusted(monkeypatch) -> None:
    monkeypatch.delenv("FREEHAND_ACP_DAEMON_TRUST_MODE", raising=False)
    monkeypatch.delenv("FREEHAND_ACP_DAEMON_TRUST", raising=False)
    assert trust_mode() == "session-untrusted"
    monkeypatch.setenv("FREEHAND_ACP_DAEMON_TRUST_MODE", "trust")
    assert trust_mode() == "trust"
    monkeypatch.setenv("FREEHAND_ACP_DAEMON_TRUST_MODE", "ask")
    assert trust_mode() == "ask"
    monkeypatch.setenv("FREEHAND_ACP_DAEMON_TRUST_MODE", "1")
    assert trust_mode() == "trust"
