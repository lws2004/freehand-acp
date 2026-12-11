"""The ACP agent: sessions, prompts, cancellation, history and settings, on top of `freehand -p --json`.

Design choices, in keeping with Freehand's "minimal for the model":

* Nothing the model sees changes. The person's message goes to Freehand as written (mentions as `@path`, attached
  files and images as paths), and Freehand runs it exactly as `freehand -p` would.
* No permission requests: Freehand has no approval step, so the adapter never sends `session/request_permission`.
* Freehand runs its own commands. The client's file-system and terminal methods are not used; commands are shown as
  `execute` tool calls with the model's own description as the title.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from acp import PROTOCOL_VERSION, RequestError
from acp.schema import (
    AgentCapabilities,
    AgentThoughtChunk,
    AuthenticateResponse,
    AuthMethodAgent,
    CloseSessionResponse,
    ConfigOptionUpdate,
    Cost,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PromptCapabilities,
    PromptResponse,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionInfo,
    SessionInfoUpdate,
    SessionListCapabilities,
    SessionResumeCapabilities,
    SessionUpdateNotice,
    SetSessionConfigOptionResponse,
    TerminalAuthMethod,
    UsageUpdate,
)

from freehand_acp import __version__, daemon, events, freehand
from freehand_acp.events import Translator, text
from freehand_acp.paths import to_local_path
from freehand_acp.prompt import build_prompt
from freehand_acp.runner import FreehandRun
from freehand_acp.store import SessionRecord, Store, home, new_session_id

log = logging.getLogger("freehand_acp")

DEFAULT = "default"
STOP = {"done": "end_turn", "replied": "end_turn", "idle": "end_turn", "stopped_max_turns": "max_turn_requests",
        "context_full": "max_tokens", "stopped_refusal": "refusal", "interrupted": "cancelled"}
SOFT_STOPS = ("stopped_max_cost", "stopped_usage_limit")       # the turn ends; the person is told why
UNTRUSTED = "This folder is not trusted"
MODELS_TTL_S = 300.0          # how long a loaded model list is reused before a background refresh
SESSIONS_PAGE = 50            # sessions per page; clients ask again with next_cursor
SESSIONS_CACHE_S = 5.0        # how long a scan of Freehand's own sessions is reused
# Another Freehand process (a terminal, the browser, another editor window) holds the session, so Freehand did not take
# the prompt. Its SessionBusy says so; up to 0.1.4 `-p` lets it escape as a traceback (exit 1), later Freehand may end
# with a `result` line carrying the same words (microsoft/FreeHand#427).
BUSY_WORDS = "is already running in another Freehand process"
_BUSY_TRACEBACK = re.compile(r"^[\w.]*\bSessionBusy: ")
RUNNING_ELSEWHERE = ("Session is running in another Freehand process; the prompt was not sent. Let it finish there, "
                     "or close it, then send the prompt again.")
_AUTH_WORDS = re.compile(r"log ?in|sign(ed)? in|api key|credential|unauthori[sz]ed|401", re.IGNORECASE)
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][\w.:/@+-]*$")


def _prompt_blocks(value: Any) -> list[Any]:
    """Normalize an ACP prompt to content blocks; reject scalars with -32602.

    Some clients wrap the list as ``{"prompt": [...]}`` or send a scalar. Passing
    those straight to ``build_prompt`` turns into an internal error instead of a
    usable invalid-params response.
    """
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get("prompt")
    if not isinstance(value, list) or any(not hasattr(b, "get") and not hasattr(b, "type") for b in value):
        raise RequestError.invalid_params({"message": "prompt must be a list of content blocks"})
    return value


@dataclass
class SessionState:
    record: SessionRecord
    run: FreehandRun | daemon.DaemonRun | None = None
    daemon_client: daemon.DaemonClient | None = None
    cancel_requested: bool = False
    prompt_queue: list[tuple[list[Any], asyncio.Future[Any], bool]] = field(default_factory=list)
    told: set[str] = field(default_factory=set)        # one-time notes already shown in this connection
    mcp_servers: int = 0
    last_usage: tuple[Any, ...] | None = None


class FreehandAgent:
    def __init__(self, store: Store | None = None) -> None:
        self.store = store or Store()
        self.conn: Any = None
        self.sessions: dict[str, SessionState] = {}
        self.compaction = False                         # the client takes compaction_update
        self.notices = False                            # ... and notice
        self.terminal_output = False                    # ... and the _meta.terminal_* extension for command output
        self.terminal_auth = False
        self.initialized = False
        self.closed: set[str] = set()                  # closed in this connection: load or resume to use again
        self.models: list[str] | None = None
        self.models_loaded = False
        self._models_started = False
        self._models_at = 0.0
        self._refresh_started = False
        self._external_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._tasks: set[asyncio.Future[Any]] = set()

    def on_connect(self, conn: Any) -> None:
        self.conn = conn

    # ---- connection ---------------------------------------------------------------------------------------------- #
    async def initialize(self, protocol_version: int, client_capabilities: Any = None, client_info: Any = None,
                         **kwargs: Any) -> InitializeResponse:
        self.initialized = True
        log.debug("client %s, capabilities %s", client_info, client_capabilities)
        meta = getattr(client_capabilities, "field_meta", None) or {}
        self.terminal_output = bool(meta.get("terminal_output") or meta.get("terminal_output_delta"))
        session_caps = getattr(client_capabilities, "session", None)
        self.compaction = getattr(session_caps, "compaction", None) is not None
        self.notices = getattr(session_caps, "notices", None) is not None
        self.terminal_auth = bool(getattr(getattr(client_capabilities, "auth", None), "terminal", False))
        if self.terminal_auth:
            auth: list[Any] = [TerminalAuthMethod(
                type="terminal", id="freehand-login", name="Sign in to Freehand",
                description="Runs `freehand login`: ChatGPT sign-in, or an API key.", args=["--login"])]
        else:
            auth = [AuthMethodAgent(id="freehand-login", name="Freehand sign-in",
                                    description="Freehand uses its own credentials: run `freehand login` in a "
                                                "terminal.")]
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(image=True, embedded_context=True, audio=False),
                session_capabilities=SessionCapabilities(list=SessionListCapabilities(),
                                                         resume=SessionResumeCapabilities(),
                                                         close=SessionCloseCapabilities())),
            auth_methods=auth,
            agent_info=Implementation(name="freehand-acp", title="Freehand", version=__version__),
            field_meta={"steering": {"supported": True}})

    async def authenticate(self, method_id: str, **kwargs: Any) -> AuthenticateResponse:
        # Freehand reads its own credentials on every run; there is nothing to hand over here.
        return AuthenticateResponse()

    async def ext_method(self, name: str, payload: dict[str, Any]) -> Any:
        """`_session/steering`: queue by default; `interrupt: true` stops the active turn first."""
        if name not in ("session/steering", "openidea/steer"):
            raise RequestError.method_not_found(f"_{name}")
        self._require_init()
        session_id = str(payload.get("sessionId") or payload.get("session_id") or "")
        state = self._state(session_id)
        run = state.run
        if run is None or not getattr(run, "running", True):
            return {"outcome": "promptRequired", "reason": "no active turn"}
        blocks = _prompt_blocks(payload.get("prompt"))
        message, images = self._prompt_payload(blocks, state.record.id)
        if not message and not images:
            return {"outcome": "promptRequired", "reason": "empty message"}
        # Both modes queue the follow-up so the active tool call keeps its result.
        # `interrupt: true` additionally stops the current turn first (Stop+Send Now).
        interrupt = bool(payload.get("interrupt", False))
        state.prompt_queue.append((blocks, asyncio.get_running_loop().create_future(), True))
        if interrupt:
            self._background(run.cancel())
            return {"outcome": "injected"}
        return {"outcome": "queued"}

    # ---- sessions ------------------------------------------------------------------------------------------------ #
    async def new_session(self, cwd: str, mcp_servers: list[Any] | None = None, **kwargs: Any) -> NewSessionResponse:
        self._require_init()
        local = self._workdir(cwd)
        record = SessionRecord(id=new_session_id(), cwd=local, client_cwd=cwd)
        self.store.save(record)
        state = self._activate(record)
        state.mcp_servers = len(mcp_servers or [])
        await self._load_models()
        return NewSessionResponse(session_id=record.id, config_options=self._config_options(record))

    async def load_session(self, cwd: str, session_id: str, mcp_servers: list[Any] | None = None,
                           **kwargs: Any) -> LoadSessionResponse:
        self._require_init()
        record = self._find(session_id, cwd)
        state = self._activate(record)
        state.mcp_servers = len(mcp_servers or [])
        d = freehand.session_dir(record.freehand_id) if record.freehand_id else None
        if d is not None:
            for update in freehand.replay(d, record.first_prompt, terminal=self.terminal_output):
                await self._send(record.id, update)
            await self._send_usage(record)
        await self._load_models()
        return LoadSessionResponse(config_options=self._config_options(record))

    async def resume_session(self, session_id: str, cwd: str, mcp_servers: list[Any] | None = None,
                             **kwargs: Any) -> ResumeSessionResponse:
        self._require_init()
        record = self._find(session_id, cwd)
        state = self._activate(record)
        state.mcp_servers = len(mcp_servers or [])
        await self._load_models()
        return ResumeSessionResponse(config_options=self._config_options(record))

    async def list_sessions(self, cwd: str | None = None, cursor: str | None = None,
                            **kwargs: Any) -> ListSessionsResponse:
        self._require_init()
        start = self._cursor(cursor)
        local = os.path.normpath(to_local_path(cwd)) if cwd else None
        entries: dict[str, SessionInfo] = {}
        stamps: dict[str, float] = {}
        records = [r for r in self.store.all() if r.freehand_id and (local is None or os.path.normpath(r.cwd) == local)]
        for r in records:
            d = freehand.session_dir(r.freehand_id or "")
            if d is None:
                continue
            stamps[r.id] = max(r.updated, freehand.updated_at(d))
            entries[r.id] = SessionInfo(session_id=r.id, cwd=cwd or r.client_cwd, title=r.title,
                                        updated_at=freehand.iso(stamps[r.id]))
        if local is not None:                       # sessions started in Freehand itself, in this folder
            known = {r.freehand_id for r in records}
            for s in self._external_sessions(local):
                if s["id"] in known or s["id"] in entries:
                    continue
                d = freehand.session_dir(s["id"])
                title = s.get("title") or (title_from(freehand.first_message(d) or "") if d else None)
                stamps[s["id"]] = s["updated"]
                entries[s["id"]] = SessionInfo(session_id=s["id"], cwd=cwd or local, title=title or None,
                                               updated_at=freehand.iso(s["updated"]))
        ordered = sorted(entries, key=lambda k: stamps.get(k, 0), reverse=True)
        page = ordered[start:start + SESSIONS_PAGE]
        more = start + SESSIONS_PAGE < len(ordered)
        return ListSessionsResponse(sessions=[entries[k] for k in page],
                                    next_cursor=str(start + SESSIONS_PAGE) if more else None)

    @staticmethod
    def _cursor(cursor: str | None) -> int:
        """The offset a client's opaque cursor names; anything else is rejected rather than guessed."""
        if not cursor:
            return 0
        if not cursor.isdigit():
            raise RequestError.invalid_params({"message": "unknown cursor", "cursor": cursor})
        return int(cursor)

    def _external_sessions(self, local: str) -> list[dict[str, Any]]:
        """Freehand's own sessions in *local*, rescanned at most once every SESSIONS_CACHE_S (each costs file reads)."""
        now = time.monotonic()
        cached = self._external_cache.get(local)
        if cached is not None and now - cached[0] < SESSIONS_CACHE_S:
            return cached[1]
        found = freehand.sessions_in(local)
        self._external_cache[local] = (now, found)
        return found

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse:
        self._require_init()
        state = self.sessions.pop(session_id, None)
        self.closed.add(session_id)
        if state is not None and state.run is not None:
            await state.run.cancel()
        return CloseSessionResponse()

    async def set_config_option(self, config_id: str, session_id: str, value: str | bool,
                                **kwargs: Any) -> SetSessionConfigOptionResponse:
        self._require_init()
        state = self._state(session_id)
        record = state.record
        choice = None if value in (DEFAULT, "", None) else str(value)
        if config_id == "model":
            if choice is not None and not _MODEL_NAME.match(choice):
                raise RequestError.invalid_params({"message": f"not a model name: {choice!r}"})
            record.model = choice
            cfg = freehand.defaults()
            offered = freehand.efforts(cfg, record.model or cfg.get("model"))
            record.effort = freehand.fit_effort(record.effort, offered)
        elif config_id == "effort":
            cfg = freehand.defaults()
            if choice is not None and choice not in freehand.efforts(cfg, record.model or cfg.get("model")):
                raise RequestError.invalid_params({"message": f"unknown effort: {choice!r}"})
            record.effort = choice
        else:
            raise RequestError.invalid_params({"message": f"unknown option: {config_id!r}"})
        self.store.save(record)
        return SetSessionConfigOptionResponse(config_options=self._config_options(record))

    # ---- prompt turn --------------------------------------------------------------------------------------------- #
    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        self._require_init()
        prompt = _prompt_blocks(prompt)
        state = self._state(session_id)
        record = state.record
        if state.run is not None and getattr(state.run, "running", True):
            # Match pi-acp: a prompt sent during a turn waits for that turn to finish
            # instead of interrupting the active tool call. Only the coroutine that owns
            # the turn loop executes queued messages; nested calls must not start a
            # second loop or they would wait on themselves.
            waiter = asyncio.get_running_loop().create_future()
            state.prompt_queue.append((prompt, waiter, False))
            return await waiter
        message, images = self._prompt_payload(prompt, record.id)
        if not message and not images:
            return PromptResponse(stop_reason="end_turn")
        owner = state.run is None
        try:
            response = await self._run_turn(record, message, images)
        except BaseException as exc:
            self._answer_queue(state, exc)          # queued prompts must not wait forever
            raise
        if not owner:
            return response
        if state.prompt_queue and response.stop_reason == "cancelled":
            # Steering's Send Now stopped this turn; that is not the caller's own cancellation.
            response = PromptResponse(stop_reason="end_turn")
        return await self._drain(state, response)

    async def _drain(self, state: SessionState, own: PromptResponse) -> PromptResponse:
        """Run the prompts queued behind a turn; each is answered by its own waiter, this turn by *own*."""
        while state.prompt_queue:
            blocks, waiter, _keep = state.prompt_queue.pop(0)
            if waiter.done():                       # cancel already answered it
                continue
            message, images = self._prompt_payload(blocks, state.record.id)
            if not message and not images:
                waiter.set_result(PromptResponse(stop_reason="end_turn"))
                continue
            try:
                response = await self._run_turn(state.record, message, images)
            except BaseException as exc:
                self._answer(waiter, exc)
                if not isinstance(exc, Exception):
                    raise
            else:
                if not waiter.done():
                    waiter.set_result(response)
        return own

    def _answer_queue(self, state: SessionState, exc: BaseException) -> None:
        queued, state.prompt_queue = state.prompt_queue, []
        for _blocks, waiter, _keep in queued:
            self._answer(waiter, exc)

    def _prompt_payload(self, blocks: list[Any], session_id: str) -> tuple[str, list[dict[str, str]]]:
        """Build a prompt with paths only for headless runs; daemon sends native image attachments."""
        return build_prompt(blocks, home() / "attachments" / session_id,
                            include_image_paths=not daemon.daemon_mode())

    @staticmethod
    def _answer(waiter: asyncio.Future[Any], exc: BaseException) -> None:
        if waiter.done():
            return
        if isinstance(exc, Exception):
            waiter.set_exception(exc)
        else:
            waiter.cancel()

    async def _run_turn(self, record: SessionRecord, message: str,
                        images: list[dict[str, str]]) -> PromptResponse:
        """One turn on the Freehand session: start the run, stream it, and settle its outcome."""
        state = self._state(record.id)
        run, resumed = await self._start_run(record, message, images)
        translator = Translator(uuid.uuid4().hex[:8], compaction=self.compaction, terminal=self.terminal_output)
        try:
            await run.start()
        except FileNotFoundError:
            state.run = None
            raise RequestError(-32603, "Freehand is not installed or not on PATH. Install it "
                                       "(https://github.com/microsoft/FreeHand) or set FREEHAND_ACP_FREEHAND.")
        except OSError as exc:
            state.run = None
            raise RequestError(-32603, f"Could not start Freehand: {exc}") from None
        if not resumed and record.title:
            await self._send(record.id, SessionInfoUpdate(title=record.title))
        if state.mcp_servers and "mcp" not in state.told:
            state.told.add("mcp")
            await self._note(record.id, "MCP servers from the editor are not passed to Freehand",
                             "Add them to Freehand itself with `freehand mcp add`.")
        if state.cancel_requested:                    # cancelled while it was starting
            await run.cancel()
        try:
            async for raw_event in run.events():
                event = daemon.normalize(raw_event) if isinstance(run, daemon.DaemonRun) else raw_event
                if event is None:
                    continue
                for update in translator.translate(event):
                    await self._send(record.id, update)
                kind = event.get("type")
                if kind == "session" and event.get("id"):
                    record.freehand_id = str(event["id"])
                    self.store.save(record)
                elif kind in ("model_call", "tool_end", "context_edit", "compaction", "result"):
                    await self._send_usage(record)
                for note in translator.notes:
                    await self._note(record.id, "freehand-acp", note)
                translator.notes.clear()
            rc = await run.wait()
        except asyncio.CancelledError:
            # The request was abandoned (the client went away): stop Freehand the way a person would, so the
            # session is left consistent and no run outlives the adapter.
            await asyncio.shield(run.cancel())
            raise
        finally:
            state.run = None
        for update in translator.close_open("failed"):
            await self._send(record.id, update)
        await self._send_usage(record)
        self.store.save(record)
        if UNTRUSTED in run.stderr_text(40) and "trust" not in state.told:
            state.told.add("trust")
            await self._note(record.id, "Project instructions not loaded",
                             "This folder is not trusted by Freehand, so its AGENTS.md and project skills are left "
                             "out. Run `freehand` in the folder once and trust it.")
        return await self._finish(record, run, translator, rc)

    async def _start_run(self, record: SessionRecord, message: str,
                         images: list[dict[str, str]]) -> tuple[Any, bool]:
        """Create or resume the Freehand session and start its run; returns the run and whether it resumed one."""
        state = self._state(record.id)
        if daemon.daemon_mode():
            resumed = bool(record.freehand_id)
            if not resumed:
                record.first_prompt = message
                record.title = record.title or title_from(message)
            if state.daemon_client is None:
                state.daemon_client = daemon.DaemonClient(record.cwd)
            client = state.daemon_client
            if not resumed:
                record.freehand_id = await asyncio.to_thread(client.create_session, record.cwd)
                self.store.save(record)
            await asyncio.to_thread(client.configure, record.freehand_id, record.model, record.effort)
            # Freehand's Web API attaches images to each message it receives.
            # Replay after a crash is handled by _daemon_run via pending_message.
            run = self._daemon_run(client, record, message, images)
        else:
            resumed = bool(record.freehand_id and freehand.session_dir(record.freehand_id))
            if not resumed:
                record.freehand_id = None
                record.first_prompt = message
                record.title = record.title or title_from(message)
            argv = [*freehand.command(), "-p", "-", "--json"]
            if resumed:
                argv += ["--resume", str(record.freehand_id)]
            if record.model:
                argv += ["--model", record.model]
            if record.effort:
                argv += ["--effort", record.effort]
            run = FreehandRun(argv, record.cwd, message, env=dict(os.environ))
        state.run, state.cancel_requested = run, False
        return run, resumed


    async def _finish(self, record: SessionRecord, run: FreehandRun | daemon.DaemonRun, translator: Translator,
                      rc: int) -> PromptResponse:
        result = translator.result
        if run.cancelled:
            return PromptResponse(stop_reason="cancelled")
        if running_elsewhere(run, result):
            raise RequestError(-32000, RUNNING_ELSEWHERE, {"sessionId": record.id})
        if result is None:
            detail = run.stderr_text() or "\n".join(run.other_output[-5:])
            raise RequestError(-32603, f"Freehand exited with code {rc} before finishing."
                                       + (f"\n{detail}" if detail else ""))
        status = str(result.get("status") or "")
        summary = str(result.get("summary") or "")
        if status in STOP:
            return PromptResponse(stop_reason=STOP[status])     # type: ignore[arg-type]
        if status in SOFT_STOPS:
            await self._send(record.id, events.AgentMessageChunk(content=text(f"\n\n[Freehand stopped: {summary}]")))
            return PromptResponse(stop_reason="end_turn")
        if translator.session is None and _AUTH_WORDS.search(summary):
            raise RequestError(-32000, "Authentication required", {"message": summary})
        raise RequestError(-32603, f"Freehand: {summary or status or 'unknown error'}")

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        state = self.sessions.get(session_id)
        if state is None:
            return
        state.cancel_requested = True
        for _queued, waiter, keep in state.prompt_queue:
            if not keep and not waiter.done():
                waiter.set_result(PromptResponse(stop_reason="cancelled"))
        state.prompt_queue = [item for item in state.prompt_queue if item[2]]
        if state.run is not None:
            await state.run.cancel()

    # ---- helpers ------------------------------------------------------------------------------------------------- #
    def _require_init(self) -> None:
        if not self.initialized:
            raise RequestError.invalid_request({"message": "send initialize first"})

    def _workdir(self, cwd: str) -> str:
        local = to_local_path(cwd)
        if not os.path.isabs(local) or not os.path.isdir(local):
            raise RequestError.invalid_params({"message": f"not a directory on this machine: {cwd} ({local})"})
        return local

    def _activate(self, record: SessionRecord) -> SessionState:
        self.closed.discard(record.id)
        state = self.sessions.get(record.id)
        if state is None:
            state = self.sessions[record.id] = SessionState(record)
        else:
            state.record = record
        return state

    def _state(self, session_id: str) -> SessionState:
        state = self.sessions.get(session_id)
        if state is None:
            record = None if session_id in self.closed else self.store.get(session_id)
            if record is None:
                raise not_found(session_id)
            state = self._activate(record)
        return state

    def _find(self, session_id: str, cwd: str) -> SessionRecord:
        """The record of an ACP session, or a new one for a session started in Freehand itself."""
        record = self.store.get(session_id)
        if record is not None:
            return record
        d = freehand.session_dir(session_id)
        if d is None:
            raise not_found(session_id)
        data = freehand.info(d)
        local = str(data.get("cwd") or to_local_path(cwd))
        record = SessionRecord(id=session_id, cwd=local, client_cwd=cwd, freehand_id=session_id,
                               title=data.get("title") or title_from(freehand.first_message(d) or "") or None,
                               first_prompt=freehand.first_message(d))
        self.store.save(record)
        return record

    def _daemon_run(self, client: Any, record: Any, message: str, images: list[dict[str, str]]) -> Any:
        """Build a daemon run that resumes replay after an ACP process restart without resending the message."""
        restore = record.pending_message == message
        if restore:
            images, last_event_id = record.pending_images, record.last_event_id
        else:
            last_event_id = None
            record.pending_message, record.pending_images, record.last_event_id = message, images, None
            self.store.save(record)
        return daemon.DaemonRun(client, str(record.freehand_id), message, images,
                                last_event_id=last_event_id,
                                on_event=lambda seq, event: self._persist_daemon_event(record, seq, event))

    def _persist_daemon_event(self, record: Any, seq: int | None, event: Any) -> None:
        if seq is not None:
            record.last_event_id = seq
        if isinstance(event, dict) and event.get("type") == "turn_end":
            record.pending_message, record.pending_images = None, []
        if event is not None:                  # one save per event, not one for the id line and one for the event
            self.store.save(record)

    async def _send(self, session_id: str, update: Any) -> None:
        if self.conn is None:
            return
        await self.conn.session_update(session_id=session_id, update=update)

    async def _note(self, session_id: str, title: str, description: str) -> None:
        if self.notices:
            await self._send(session_id, SessionUpdateNotice(severity="info", title=title, description=description))
        else:
            await self._send(session_id, AgentThoughtChunk(content=text(f"\n[{title}: {description}]\n")))

    async def _send_usage(self, record: SessionRecord) -> None:
        d = freehand.session_dir(record.freehand_id) if record.freehand_id else None
        found = freehand.usage(d) if d is not None else None
        if found is None:
            return
        used, size, cost = found
        state = self.sessions.get(record.id)
        if state is not None:
            if state.last_usage == found:
                return
            state.last_usage = found
        await self._send(record.id, UsageUpdate(used=used, size=size,
                                                cost=Cost(amount=round(cost, 4), currency="USD")
                                                if cost is not None else None))

    def _config_options(self, record: SessionRecord) -> list[Any]:
        cfg = freehand.defaults()
        default_model = str(cfg.get("model") or "Freehand's default")
        models = list(self.models or [])
        if default_model != "Freehand's default" and default_model not in models:
            models.insert(0, default_model)
        if record.model and record.model not in models:
            models.insert(0, record.model)
        default_effort = str(cfg.get("reasoning_effort") or "Freehand's default")
        efforts = freehand.efforts(cfg, record.model or cfg.get("model"))
        current_effort = freehand.fit_effort(record.effort, efforts) or DEFAULT
        return [
            SessionConfigOptionSelect(
                type="select", id="model", name="Model", category="model",
                current_value=record.model or DEFAULT,
                options=[SessionConfigSelectOption(value=DEFAULT, name=f"Default ({default_model})"),
                         *[SessionConfigSelectOption(value=m, name=m) for m in models]]),
            SessionConfigOptionSelect(
                type="select", id="effort", name="Reasoning effort", category="thought_level",
                current_value=current_effort,
                options=[SessionConfigSelectOption(value=DEFAULT, name=f"Default ({default_effort})"),
                         *[SessionConfigSelectOption(value=e, name=freehand.EFFORT_NAMES.get(e, e))
                           for e in efforts]]),
        ]

    async def _load_models(self) -> None:
        """Load `freehand models` before the session response so clients that only render config_options on
        session/new|load|resume see the full list. A list older than MODELS_TTL_S is refreshed behind the response,
        and a first call that failed is retried the same way; clients get the result through config_option_update."""
        now = time.monotonic()
        if self._models_started:
            if now - self._models_at >= MODELS_TTL_S:
                self._refresh_models()
            return
        self._models_started = True
        names = await asyncio.to_thread(fetch_models)
        self._models_at = time.monotonic()
        self._models_arrived(names, push=False)
        if not self.models_loaded:
            self._refresh_models()

    def _refresh_models(self) -> None:
        """Fetch the list off the event loop and push it to open sessions when it arrives."""
        if self._refresh_started:
            return
        self._refresh_started = True
        self._models_at = time.monotonic()
        loop = asyncio.get_running_loop()

        def work() -> None:
            names = fetch_models()
            with contextlib.suppress(RuntimeError):           # the connection closed meanwhile
                loop.call_soon_threadsafe(self._models_arrived, names, True)
        threading.Thread(target=work, name="freehand-models", daemon=True).start()

    def _models_arrived(self, names: list[str], push: bool = True) -> None:
        self._refresh_started = False
        if not names:                               # a failed refresh keeps the list already shown
            return
        self.models, self.models_loaded = names, True
        if push:
            self._background(self._push_options())

    async def _push_options(self) -> None:
        for state in list(self.sessions.values()):
            with contextlib.suppress(Exception):
                await self._send(state.record.id, ConfigOptionUpdate(config_options=self._config_options(state.record)))

    def _background(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def fetch_models() -> list[str]:
    try:
        out = subprocess.run([*freehand.command(), "models"], capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("freehand models failed: %s", exc)
        return []
    if out.returncode != 0:
        return []
    return [line.strip() for line in out.stdout.splitlines() if _MODEL_NAME.match(line.strip())]


def running_elsewhere(run: FreehandRun, result: dict[str, Any] | None) -> bool:
    """Freehand left the prompt alone because another Freehand process runs the session."""
    if result is not None:
        return result.get("status") == "error" and BUSY_WORDS in str(result.get("summary") or "")
    return any(_BUSY_TRACEBACK.match(line) for line in run.stderr_tail)


def not_found(session_id: str) -> RequestError:
    return RequestError(-32002, "Resource not found", {"sessionId": session_id})


def title_from(message: str) -> str | None:
    for line in message.splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= 60 else line[:59] + "…"
    return None
