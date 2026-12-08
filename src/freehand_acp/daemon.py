"""Experimental daemon transport for `freehand-acp`.

The default transport runs `freehand -p --json` for every prompt. This module bridges a session to
`freehand web --background`: the background server keeps a Freehand Controller alive and exposes its
events over local SSE. The adapter still speaks ACP; only the event source changes.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, AsyncIterator

from freehand_acp import freehand


class DaemonError(RuntimeError):
    pass


class DaemonClient:
    def __init__(self, cwd: str, command: list[str] | None = None) -> None:
        self.cwd = str(Path(cwd).resolve())
        self.command = command or freehand.command()
        self.base = ""
        self.token = ""
        self.errors: list[str] = []
        self._trust_retried = False

    def ensure(self, *, force: bool = False) -> None:
        if self.base and self.token and not force:
            return
        try:
            proc = subprocess.run([*self.command, "web", "--background"], cwd=self.cwd,
                                  capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DaemonError(f"Could not start Freehand's background server: {exc}") from None
        if proc.returncode:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise DaemonError(f"Freehand's background server did not start: {detail}")
        try:
            data = json.loads((proc.stdout or "").strip().splitlines()[-1])
            url = urllib.parse.urlsplit(str(data["url"]))
            token = urllib.parse.parse_qs(url.query).get("token", [""])[0]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise DaemonError("Freehand's background server returned no usable address") from exc
        if not token or url.scheme not in ("http", "https"):
            raise DaemonError("Freehand's background server returned no usable token")
        self.base = urllib.parse.urlunsplit((url.scheme, url.netloc, "", "", ""))
        self.token = token

    def invalidate(self) -> None:
        """Forget a dead address so the next request starts or finds the current server."""
        self.base = ""
        self.token = ""

    def request(self, method: str, path: str, data: dict[str, Any] | None = None,
                *, stream: bool = False, last_event_id: int | None = None,
                retry: bool = True) -> Any:
        self.ensure()
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=30 if not stream else None)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            try:
                payload = json.loads(detail or "{}")
            except ValueError:
                payload = {}
            code = str(payload.get("code") or "")
            if code == "needs_trust" and not self._trust_retried:
                folder = str(payload.get("project") or self.cwd)
                if method == "POST" and path == "/api/sessions":
                    self._trust_retried = True
                    try:
                        mode = trust_mode()
                        if mode == "trust":
                            self.request("POST", "/api/trust", {"cwd": folder, "trusted": True})
                        else:
                            # Create this session without project-local instructions/skills/extensions.
                            # Freehand has no API to restore "undecided", so this writes an explicit
                            # untrusted decision: safer than trusting, and visible in the UI.
                            self.request("POST", "/api/trust", {"cwd": folder, "trusted": False})
                        return self.request(method, path, data)
                    finally:
                        self._trust_retried = False
            raise DaemonError(detail or f"Freehand service returned {exc.code}") from None
        except (OSError, urllib.error.URLError):
            # The resident server may have been recycled. Only safe calls are retried: POST /message may
            # already have been queued, so replaying it would duplicate a turn.
            if retry and (method == "GET" or path.endswith("/config") or path.endswith("/flag")):
                self.invalidate()
                self.ensure(force=True)
                return self.request(method, path, data, stream=stream,
                                    last_event_id=last_event_id, retry=False)
            raise DaemonError("Freehand service is unreachable") from None
        if stream:
            return resp
        try:
            raw = resp.read()
            return json.loads(raw or b"{}")
        except (ValueError, OSError) as exc:
            raise DaemonError(f"Freehand service returned invalid JSON: {exc}") from None
        finally:
            resp.close()

    def create_session(self, cwd: str) -> str:
        data = self.request("POST", "/api/sessions", {"cwd": str(Path(cwd).resolve())})
        sid = str(data.get("id") or "")
        if not sid:
            raise DaemonError("Freehand service created no session")
        # Keep ACP sessions out of the desktop sidebar, while leaving them searchable.
        with contextlib.suppress(Exception):
            self.request("POST", f"/api/sessions/{sid}/flag", {"name": "archived", "on": True})
        return sid

    def configure(self, sid: str, model: str | None, effort: str | None) -> None:
        for key, value in (("model", model), ("reasoning_effort", effort)):
            if value:
                self.request("POST", f"/api/sessions/{sid}/config", {"key": key, "value": value})

    def send(self, sid: str, text: str, images: list[dict[str, str]] | None = None) -> None:
        data: dict[str, Any] = {"text": text, "mode": "queue"}
        if images:
            data["images"] = images
        self.request("POST", f"/api/sessions/{sid}/message", data)

    def interrupt(self, sid: str) -> None:
        with contextlib.suppress(Exception):
            self.request("POST", f"/api/sessions/{sid}/interrupt", {})

    def events(self, sid: str, last_event_id: int | None = None) -> Any:
        return self.request("GET", f"/api/sessions/{sid}/events", stream=True,
                            last_event_id=last_event_id)


RECONNECT_LIMIT = 5                                # consecutive reconnects without an event before giving up
RECONNECT_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0)      # seconds to wait before each, the last repeated


class DaemonRun:
    """One prompt delivered to a resident Freehand Controller, read back as normalized JSON events."""

    def __init__(self, client: DaemonClient, sid: str, message: str,
                 images: list[dict[str, str]] | None = None, *, last_event_id: int | None = None,
                 on_event: Any = None) -> None:
        self.client, self.sid, self.message = client, sid, message
        self.images = images or []
        self.last_event_id = last_event_id
        self.on_event = on_event
        self.already_sent = last_event_id is not None
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pump: threading.Thread | None = None
        self.stop = threading.Event()
        self.response: Any = None
        self.cancelled = False
        self.errors: list[str] = []

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        ready = threading.Event()
        self.pump = threading.Thread(target=self._read, args=(ready,), name="freehand-acp-sse", daemon=True)
        self.pump.start()
        if not await asyncio.to_thread(ready.wait, 10):
            self.stop.set()
            raise DaemonError("Freehand's event stream did not open")
        if not self.already_sent:
            await asyncio.to_thread(self.client.send, self.sid, self.message, self.images)
            self.already_sent = True

    def _pause(self, failures: int) -> bool:
        """Wait before the next reconnect: True when the run was stopped in the meantime."""
        return self.stop.wait(RECONNECT_DELAYS[min(failures, len(RECONNECT_DELAYS)) - 1])

    def _read(self, ready: threading.Event) -> None:
        resp = None
        last_event_id = self.last_event_id
        failures = 0                                   # reconnects since the last event read, not since the turn began
        try:
            while not self.stop.is_set():
                try:
                    resp = self.client.events(self.sid, last_event_id)
                except Exception:
                    # The server may still be starting after a recycle; opening again is safe (no message sent).
                    failures += 1
                    if failures > RECONNECT_LIMIT:
                        raise
                    if self._pause(failures):
                        return
                    continue
                self.response = resp
                ready.set()
                progressed = False
                for raw in resp:
                    if self.stop.is_set():
                        return
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith("id:"):
                        value = line[3:].strip()
                        if value.isdigit():
                            last_event_id = int(value)
                            self.last_event_id = last_event_id
                            if self.on_event is not None:
                                self.on_event(last_event_id, None)
                        continue
                    if not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(event, dict) and self.loop is not None:
                        progressed = True
                        if self.on_event is not None:
                            self.on_event(last_event_id, event)
                        self.loop.call_soon_threadsafe(self.queue.put_nowait, event)
                        if event.get("type") == "turn_end":
                            self.loop.call_soon_threadsafe(self.queue.put_nowait, None)
                            return
                # The stream ended without turn_end (server recycled): retry from the last event.
                with contextlib.suppress(Exception):
                    resp.close()
                resp = None
                failures = 0 if progressed else failures + 1
                if failures > RECONNECT_LIMIT:
                    raise DaemonError("Freehand's event stream kept ending before the turn finished")
                if failures and self._pause(failures):
                    return
        except Exception as exc:                            # surfaced by the run, not shown to the model
            self.errors.append(f"{exc.__class__.__name__}: {exc}")
            if self.loop is not None:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, None)
        finally:
            if resp is not None:
                with contextlib.suppress(Exception):
                    resp.close()
            if self.response is resp:
                self.response = None
            ready.set()

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            event = await self.queue.get()
            if event is None:
                break
            yield event

    async def wait(self) -> int:
        if self.pump is not None:
            await asyncio.to_thread(self.pump.join, 2)
        return 0

    async def cancel(self) -> None:
        self.cancelled = True
        self.stop.set()
        await asyncio.to_thread(self.client.interrupt, self.sid)
        resp, self.response = self.response, None
        if resp is not None:
            with contextlib.suppress(Exception):
                resp.close()
        # A client can block inside the SSE response iterator; closing it may not wake the reader.
        # End the consumer independently so the prompt returns as soon as Stop is pressed.
        self.queue.put_nowait(None)

    def stderr_text(self, lines: int = 12) -> str:
        return "\n".join(self.errors[-lines:])


def normalize(event: dict[str, Any]) -> dict[str, Any] | None:
    """Turn a Controller event into the shape the headless Translator already understands."""
    kind = event.get("type")
    if kind == "text":
        return {"type": "text", "delta": str(event.get("delta") or "")}
    if kind == "reasoning":
        return {"type": "reasoning", "delta": str(event.get("delta") or "")}
    if kind == "tool_start":
        return {"type": "tool_start", "name": event.get("name") or "tool", "args": event.get("args") or {}}
    if kind == "tool_end":
        output = str(event.get("output") or "")
        suffix = "[exit 0, 0.0s]" if event.get("ok") is not False else "[exit 1, 0.0s]"
        return {"type": "tool_end", "name": event.get("name") or "tool",
                "result": (output.rstrip("\n") + "\n" if output else "") + suffix}
    if kind in ("context_edit", "compaction_start", "compaction", "compaction_failed", "retry"):
        return dict(event)
    if kind == "turn_end":
        return {"type": "result", "status": event.get("status") or "error",
                "summary": str(event.get("summary") or "")}
    return None


def daemon_mode() -> bool:
    """Daemon is the default; `FREEHAND_ACP_MODE=headless` opts back into one process per prompt."""
    return os.environ.get("FREEHAND_ACP_MODE", "daemon").strip().lower() in ("daemon", "web", "background")


def trust_mode() -> str:
    """Default: continue this session without project-local trust. Explicit `trust` persists a decision."""
    raw = os.environ.get("FREEHAND_ACP_DAEMON_TRUST_MODE",
                         os.environ.get("FREEHAND_ACP_DAEMON_TRUST", "")).strip().lower()
    if raw in ("1", "true", "yes", "on", "trust"):
        return "trust"
    if raw in ("ask", "error", "strict"):
        return "ask"
    return "session-untrusted"
