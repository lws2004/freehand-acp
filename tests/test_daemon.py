"""Offline tests for the experimental daemon transport bridge."""
from __future__ import annotations

import asyncio
import json
import threading
import urllib.request

from pathlib import Path

from freehand_acp import daemon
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

    def fake_events(self, sid, last_event_id=None):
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

    monkeypatch.setattr(DaemonClient, "events", lambda self, sid, last_event_id=None: Resp())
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


def test_request_retries_idempotent_call_after_daemon_restart(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    class Resp:
        def read(self):
            return b'{"ok": true}'

        def close(self) -> None:
            pass

    def fake_urlopen(req, timeout=None):
        calls.append((req.get_method(), req.full_url))
        if len(calls) == 1:
            raise OSError("connection refused")
        return Resp()

    ensured: list[bool] = []

    def fake_ensure(self, *, force=False):
        ensured.append(force)
        if force:
            self.base, self.token = "http://127.0.0.1:2", "new"

    monkeypatch.setattr(DaemonClient, "ensure", fake_ensure)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = DaemonClient("/tmp")
    client.base, client.token = "http://127.0.0.1:1", "old"
    assert client.request("POST", "/api/sessions/sid/config", {"key": "model", "value": "m"}) == {"ok": True}
    assert calls == [
        ("POST", "http://127.0.0.1:1/api/sessions/sid/config"),
        ("POST", "http://127.0.0.1:2/api/sessions/sid/config"),
    ]
    assert True in ensured


def test_send_does_not_retry_after_daemon_restart(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def fake_urlopen(req, timeout=None):
        calls.append((req.get_method(), req.full_url))
        raise OSError("connection refused")

    monkeypatch.setattr(DaemonClient, "ensure", lambda self, *, force=False: None)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = DaemonClient("/tmp")
    client.base, client.token = "http://127.0.0.1:1", "old"
    try:
        client.send("sid", "Say hello")
    except DaemonError:
        pass
    assert calls == [("POST", "http://127.0.0.1:1/api/sessions/sid/message")]


def test_daemon_run_resumes_sse_after_stream_ends(monkeypatch) -> None:
    streams = [
        "id: 1\ndata: {\"type\": \"text\", \"delta\": \"Hello\"}\n\n",
        "id: 2\ndata: {\"type\": \"turn_end\", \"status\": \"done\", \"summary\": \"Hello\"}\n\n",
    ]
    opened: list[int | None] = []
    sent: list[str] = []

    class Resp:
        def __init__(self, raw: str) -> None:
            self.lines = iter(line.encode() for line in raw.splitlines(keepends=True))

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.lines)

        def close(self) -> None:
            pass

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        return Resp(streams[len(opened) - 1])

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: sent.append(text))

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "Say hello")
        await run.start()
        return [event async for event in run.events()]

    got = asyncio.run(go())
    assert opened == [None, 1]
    assert sent == ["Say hello"]
    assert [e["type"] for e in got] == ["text", "turn_end"]


def test_daemon_run_resumes_without_resending_persisted_message(monkeypatch) -> None:
    raw = "id: 7\ndata: {\"type\": \"turn_end\", \"status\": \"done\", \"summary\": \"ok\"}\n\n"
    opened: list[int | None] = []
    sent: list[str] = []

    class Resp:
        def __init__(self) -> None:
            self.lines = iter(line.encode() for line in raw.splitlines(keepends=True))

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.lines)

        def close(self) -> None:
            pass

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        return Resp()

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: sent.append(text))

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "Say hello", last_event_id=6)
        await run.start()
        return [event async for event in run.events()]

    got = asyncio.run(go())
    assert opened == [6]
    assert sent == []
    assert [e["type"] for e in got] == ["turn_end"]


class _Stream:
    """One SSE response: the given lines, then the end of the stream."""

    def __init__(self, raw: str = "") -> None:
        self.lines = iter(line.encode() for line in raw.splitlines(keepends=True))

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.lines)

    def close(self) -> None:
        pass


def test_daemon_run_reopens_after_stream_open_fails(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "RECONNECT_DELAYS", (0.0,))
    opened: list[int | None] = []
    sent: list[str] = []
    stream = "id: 1\ndata: {\"type\": \"turn_end\", \"status\": \"done\", \"summary\": \"ok\"}\n\n"

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        if len(opened) == 1:
            raise DaemonError("Freehand service is unreachable")
        return _Stream(stream)

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: sent.append(text))

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "Say hello")
        await run.start()
        return [event async for event in run.events()]

    got = asyncio.run(go())
    assert opened == [None, None]
    assert sent == ["Say hello"]
    assert [e["type"] for e in got] == ["turn_end"]


def test_daemon_run_keeps_reconnecting_after_events_were_read(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "RECONNECT_DELAYS", (0.0,))
    streams = [
        "id: 1\ndata: {\"type\": \"text\", \"delta\": \"Hel\"}\n\n",
        "",                                            # the server recycles again after progress was made
        "id: 3\ndata: {\"type\": \"turn_end\", \"status\": \"done\", \"summary\": \"ok\"}\n\n",
    ]
    opened: list[int | None] = []

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        return _Stream(streams[len(opened) - 1])

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: None)

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "hi")
        await run.start()
        return [event async for event in run.events()]

    got = asyncio.run(go())
    assert opened == [None, 1, 1] and [e["type"] for e in got] == ["text", "turn_end"]


def test_daemon_run_gives_up_after_repeated_empty_streams(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "RECONNECT_DELAYS", (0.0,))
    monkeypatch.setattr(daemon, "RECONNECT_LIMIT", 2)
    opened: list[int | None] = []

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        return _Stream()

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: None)

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "hi")
        await run.start()
        return [event async for event in run.events()], run

    got, run = asyncio.run(go())
    assert got == [] and len(opened) == 3
    assert "kept ending" in run.errors[-1]


def test_daemon_run_gives_up_when_stream_never_opens(monkeypatch) -> None:
    monkeypatch.setattr(daemon, "RECONNECT_DELAYS", (0.0,))
    monkeypatch.setattr(daemon, "RECONNECT_LIMIT", 2)
    opened: list[int | None] = []

    def fake_events(self, sid, last_event_id=None):
        opened.append(last_event_id)
        raise DaemonError("Freehand service is unreachable")

    monkeypatch.setattr(DaemonClient, "events", fake_events)
    monkeypatch.setattr(DaemonClient, "send", lambda self, sid, text, images: None)

    async def go():
        run = DaemonRun(DaemonClient("/tmp"), "sid-1", "hi")
        await run.start()
        return [event async for event in run.events()], run

    got, run = asyncio.run(go())
    assert got == [] and len(opened) == 3
    assert "unreachable" in run.errors[-1]
