"""freehand-acp end to end against a real Freehand, offline: the checks the fake `freehand` cannot make.

    FREEHAND_ACP_FREEHAND="<freehand command>" python tests/upstream/smoke.py

Freehand (from $FREEHAND_ACP_FREEHAND, else `freehand` on PATH) talks to the scripted model service in fake_model.py; no
real service is called and no key is needed. Everything lives in a temporary folder that is removed afterwards. Two
adapter processes stand in for two editor windows. Exits 1 at the first failed check.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from acp import PROTOCOL_VERSION, RequestError, spawn_agent_process
from acp.schema import ClientCapabilities, TextContentBlock

sys.path.insert(0, str(Path(__file__).parent))
from fake_model import KEY_ENV, MODELS, Service  # noqa: E402

STEP_S = 90.0                      # the longest any one request may take


class Failed(Exception):
    pass


def check(ok: Any, what: str, detail: Any = "") -> None:
    if not ok:
        raise Failed(f"{what}" + (f"\n    got: {detail!r}"[:2000] if detail != "" else ""))
    print(f"  ok  {what}", flush=True)


class Client:
    """An editor: records what the adapter sends, as the JSON the client receives."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self.updates.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))

    async def request_permission(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("freehand-acp never asks for permission")

    def since(self, mark: int, kind: str | None = None) -> list[dict[str, Any]]:
        return [u for u in self.updates[mark:] if kind is None or u["sessionUpdate"] == kind]

    def said(self, mark: int, kind: str = "agent_message_chunk") -> str:
        return "".join(u["content"].get("text", "") for u in self.since(mark, kind))

    async def wait_for(self, mark: int, kind: str, what: str, timeout: float = STEP_S) -> dict[str, Any]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            found = self.since(mark, kind)
            if found:
                return found[-1]
            await asyncio.sleep(0.1)
        raise Failed(f"no {kind} within {timeout:.0f}s ({what})")


def blocks(text: str) -> list[TextContentBlock]:
    return [TextContentBlock(type="text", text=text)]


def options(resp: Any) -> dict[str, tuple[str, list[str]]]:
    return {o.id: (o.current_value, [x.value for x in o.options]) for o in resp.config_options or []}


def tool_text(update: dict[str, Any]) -> str:
    """The command output an update carries, in either form the adapter sends."""
    meta = update.get("_meta") or {}
    parts = [str((meta.get("terminal_output") or {}).get("data") or "")]
    for c in update.get("content") or []:
        parts.append(str((c.get("content") or {}).get("text") or ""))
    return "\n".join(parts)


async def prompt(conn: Any, sid: str, text: str) -> Any:
    return await asyncio.wait_for(conn.prompt(session_id=sid, prompt=blocks(text)), STEP_S)


async def scenario(env: dict[str, str], wd: Path, service: Service) -> None:
    py = [sys.executable, "-m", "freehand_acp"]
    a = Client()
    async with spawn_agent_process(a, *py, env=env, cwd=str(wd)) as (conn, _):
        print("editor A (renders command output in a terminal view, as Zed does)")
        init = await conn.initialize(protocol_version=PROTOCOL_VERSION,
                                     client_capabilities=ClientCapabilities(field_meta={"terminal_output": True}))
        caps = init.agent_capabilities
        check(init.agent_info.name == "freehand-acp" and caps.load_session and caps.session_capabilities.list,
              "initialize: load and list sessions", init)

        s = await conn.new_session(cwd=str(wd), mcp_servers=[])
        sid = s.session_id
        opts = options(s)
        check({"model", "effort"} <= set(opts) and "high" in opts["effort"][1], "session/new: model and effort", opts)
        pushed = await a.wait_for(0, "config_option_update", "`freehand models` read from the service")
        models = {o["id"]: [x["value"] for x in o["options"]] for o in pushed["configOptions"]}["model"]
        check(set(MODELS) <= set(models), "`freehand models` lists the service's models", models)

        r = await conn.set_config_option(config_id="model", session_id=sid, value="fake-b")
        r = await conn.set_config_option(config_id="effort", session_id=sid, value="high")
        check(options(r)["model"][0] == "fake-b" and options(r)["effort"][0] == "high", "model and effort set",
              options(r))

        mark, asked = len(a.updates), len(service.requests())
        resp = await prompt(conn, sid, "RUN: printf 'line1\\nline2\\n' > out.txt; cat out.txt")
        check(resp.stop_reason == "end_turn", "command turn ends with end_turn", resp.stop_reason)
        starts = a.since(mark, "tool_call")
        check(starts and starts[0]["kind"] == "execute" and "printf 'line1" in starts[0]["title"],
              "the command shows as an execute tool call titled with the command", starts)
        ends = [u for u in a.since(mark, "tool_call_update") if u.get("status")]
        check(ends and ends[-1]["status"] == "completed" and "line1\nline2" in tool_text(ends[-1]),
              "its output arrives in the terminal view", ends[-1:] or a.since(mark))
        check((ends[-1].get("_meta") or {}).get("terminal_exit", {}).get("exit_code") == 0, "exit code 0 reported",
              ends[-1].get("_meta"))
        check(a.said(mark).startswith("DONE line1"), "the reply after the command", a.said(mark))
        check(a.since(mark, "usage_update"), "usage reported")
        check(a.since(mark, "session_info_update"), "the session gets a title")
        check((wd / "out.txt").read_text() == "line1\nline2\n", "the command ran in the session's folder")
        sent = service.requests()[asked:]
        check(sent and all(q["model"] == "fake-b" and q["effort"] == "high" for q in sent),
              "Freehand asked the service for the chosen model and effort", sent)

        mark = len(a.updates)
        resp = await prompt(conn, sid, "RUN: echo failing; exit 3")
        ends = [u for u in a.since(mark, "tool_call_update") if u.get("status")]
        check(resp.stop_reason == "end_turn" and ends and ends[-1]["status"] == "failed"
              and (ends[-1].get("_meta") or {}).get("terminal_exit", {}).get("exit_code") == 3,
              "a failing command: status failed, exit code 3", ends[-1:])

        mark = len(a.updates)
        started = time.monotonic()
        task = asyncio.create_task(prompt(conn, sid, "RUN: printf started; sleep 30; touch should-not-exist"))
        await a.wait_for(mark, "tool_call", "the long command starting")
        await asyncio.sleep(1)
        await conn.cancel(session_id=sid)
        resp = await task
        took = time.monotonic() - started
        ends = [u for u in a.since(mark, "tool_call_update") if u.get("status")]
        check(resp.stop_reason == "cancelled" and took < 25, f"cancel stops the command ({took:.1f}s)",
              resp.stop_reason)
        check(ends and ends[-1]["status"] == "failed", "the cancelled command is closed", ends[-1:])
        await asyncio.sleep(1)
        check(not (wd / "should-not-exist").exists(), "the cancelled command did not go on")

        mark = len(a.updates)
        resp = await prompt(conn, sid, "hello again")
        check(resp.stop_reason == "end_turn" and a.said(mark) == "OK", "the session goes on after a cancel",
              a.said(mark))

        listed = await conn.list_sessions(cwd=str(wd))
        mine = [x for x in listed.sessions if x.session_id == sid]
        check(mine and (mine[0].title or "").startswith("RUN: printf"), "session/list has the session with its title",
              [(x.session_id, x.title) for x in listed.sessions])

        # A second editor window opens the same session while the first is running a command in it.
        mark = len(a.updates)
        running = asyncio.create_task(prompt(conn, sid, "RUN: sleep 6"))
        running.add_done_callback(lambda t: t.cancelled() or t.exception())    # a failed check leaves it behind
        await a.wait_for(mark, "tool_call", "the command that keeps the session busy")
        b = Client()
        async with spawn_agent_process(b, *py, env=env, cwd=str(wd)) as (conn_b, _):
            print("editor B (no terminal view): opens the same session")
            await conn_b.initialize(protocol_version=PROTOCOL_VERSION, client_capabilities=ClientCapabilities())
            await asyncio.wait_for(conn_b.load_session(cwd=str(wd), session_id=sid, mcp_servers=[]), STEP_S)
            users = b.said(0, "user_message_chunk")
            check("RUN: printf 'line1" in users and "hello again" in users, "session/load replays the person's messages",
                  users)
            replayed = [u for u in b.since(0, "tool_call_update") if "line1\nline2" in tool_text(u)]
            check(replayed and any("printf 'line1" in u.get("title", "") for u in b.since(0, "tool_call")),
                  "... the commands with their output", b.since(0, "tool_call")[:2])
            check("DONE line1" in b.said(0) and "OK" in b.said(0), "... and the replies", b.said(0))

            asked = len(service.requests())
            try:
                await prompt(conn_b, sid, "busy probe")
                error: Any = None
            except RequestError as exc:
                error = exc
            message = str(error) if error is not None else ""
            check(error is not None and error.code == -32000 and "another Freehand process" in message
                  and "Traceback" not in message,
                  "a prompt while another Freehand runs the session: -32000, without a traceback",
                  (getattr(error, "code", None), message))
            check(not any("busy probe" in q["user"] for q in service.requests()[asked:]),
                  "... and it was not sent to the model")

            resp = await running
            check(resp.stop_reason == "end_turn", "the first window's command finishes", resp.stop_reason)
            mark = len(b.updates)
            resp = await prompt(conn_b, sid, "after the other window")
            check(resp.stop_reason == "end_turn" and b.said(mark) == "OK", "then the second window can go on",
                  b.said(mark))


def freehand_version(env: dict[str, str]) -> str:
    command = shlex.split(env.get("FREEHAND_ACP_FREEHAND") or "freehand")
    try:
        return subprocess.run([*command, "--version"], capture_output=True, text=True, timeout=60,
                              env=env).stdout.strip()
    except OSError as exc:
        return f"not runnable: {exc}"


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="freehand-acp-smoke-"))
    fh_home, acp_home, wd = base / "freehand-home", base / "acp-home", base / "work"
    wd.mkdir()
    service = Service(base / "requests.jsonl")
    service.configure(fh_home)
    env = {**os.environ, "FREEHAND_HOME": str(fh_home), "FREEHAND_ACP_HOME": str(acp_home), KEY_ENV: "offline"}
    print(f"{freehand_version(env)}, model service {service.url}", flush=True)
    try:
        asyncio.run(scenario(env, wd, service))
    except Failed as exc:
        print(f"FAILED  {exc}", flush=True)
        return 1
    finally:
        service.close()
        shutil.rmtree(base, ignore_errors=True)
    print("all checks passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
