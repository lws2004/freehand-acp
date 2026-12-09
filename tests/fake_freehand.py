"""A stand-in for `freehand` that prints scripted schema-1 events, for offline tests.

The prompt (standard input) picks the script: SLOW waits in a command until interrupted, FAIL ends in an error,
NOAUTH fails before a session exists, CRASH exits without a result, EDIT edits the context, FAILTOOL has a command
exit 1, MAXTURNS stops at the turn limit, UNTRUSTED warns about the folder. On --resume, BUSYTRACE and BUSYRESULT find
the session held by another Freehand process, as Freehand 0.1.4 reports it (a traceback) and as a fix of #427 would (a
result line, exit 2). Every call is logged to $FAKE_FH_LOG.
"""
from __future__ import annotations

import json
import os
import random
import signal
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def journal(d: Path, **entry) -> None:
    with open(d / "log" / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), **entry}, ensure_ascii=False) + "\n")


def main(argv: list[str]) -> int:
    log = os.environ.get("FAKE_FH_LOG")
    task = sys.stdin.read() if "-p" in argv and argv[argv.index("-p") + 1] == "-" else ""
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": argv, "task": task, "cwd": os.getcwd()}) + "\n")
    if argv and argv[0] == "models":
        print("fake-model-a\nfake-model-b")
        return 0
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    if resume and ("BUSYTRACE" in task or "BUSYRESULT" in task):
        d = HOME / "sessions" / resume
        busy = f"session {resume} is already running in another Freehand process"
        emit({"type": "session", "schema": 1, "id": resume, "path": str(d), "version": "0.1.4", "resumed": True})
        if "BUSYTRACE" in task:
            print("Traceback (most recent call last):\n"
                  '  File "freehand/runtime/agent.py", line 1584, in _session_lock\n'
                  f'    raise SessionBusy(f"session {{self.h.name}} is already running in another Freehand process")'
                  f"\nfreehand.runtime.agent.SessionBusy: {busy}", file=sys.stderr)
            return 1
        print(busy, file=sys.stderr)
        emit({"type": "result", "status": "error", "summary": busy, "session": str(d)})
        return 2
    if "NOAUTH" in task:
        print("Not signed in with ChatGPT (`freehand login`).", file=sys.stderr)
        emit({"type": "result", "status": "error", "summary": "Not signed in (`freehand login`), and no API key."})
        return 2
    if "UNTRUSTED" in task:
        print("This folder is not trusted, so its AGENTS.md and project skills are left out.", file=sys.stderr)
    sid = resume or time.strftime("%Y%m%d-%H%M%S-") + f"{random.randrange(16 ** 6):06x}"
    d = HOME / "sessions" / sid
    (d / "log").mkdir(parents=True, exist_ok=True)
    (d / ".state").mkdir(exist_ok=True)
    if not resume:
        (d / "session.json").write_text(json.dumps({"id": sid, "cwd": os.getcwd(), "interactive": False}))
        (d / "config.json").write_text(json.dumps({"model": "fake-model-a", "context_window": 1000}))
        (d / "task.md").write_text(f"<context>\n<environment>\ncwd: {os.getcwd()}\n</environment>\n</context>\n\n"
                                   f"{task}\n")
    else:
        journal(d, kind="user", text=task, images=0)
    (d / ".state" / "meta.json").write_text(json.dumps({"last_context_tokens": 120, "cost_usd": 0.0123}))
    emit({"type": "session", "schema": 1, "id": sid, "path": str(d), "version": "0.1.1", "resumed": bool(resume)})
    emit({"type": "model_call", "turn": 1})
    if "CRASH" in task:
        print("Traceback (most recent call last):\nRuntimeError: fake crash", file=sys.stderr)
        return 3
    if "SLOW" in task:
        args = {"command": "sleep 30", "description": "Wait a long time", "timeout_s": 60}
        emit({"type": "tool_start", "name": "bash", "args": args})
        journal(d, kind="tool_call", tool="bash", args=json.dumps(args))
        try:
            time.sleep(3)                             # the command says sleep 30; wait less so tests stay quick
        except KeyboardInterrupt:
            journal(d, kind="interrupt")
            return 130
        emit({"type": "text", "delta": "Done."})
        emit({"type": "result", "status": "done", "summary": "Done."})
        return 0
    emit({"type": "reasoning", "delta": "Thinking it over."})
    emit({"type": "text", "delta": ""})
    emit({"type": "text", "delta": "Hel"})
    emit({"type": "text", "delta": "lo. "})
    args = {"command": "echo hi", "description": "Say hi", "timeout_s": 10}
    emit({"type": "tool_start", "name": "bash", "args": args})
    journal(d, kind="tool_call", tool="bash", args=json.dumps(args))
    emit({"type": "tool_end", "name": "bash", "result": "hi\n[exit 0, 0.0s]"})
    outputs = d / "log" / "outputs"
    outputs.mkdir(exist_ok=True)
    saved = outputs / f"t{len(list(outputs.iterdir())) + 1:03d}_c1.txt"
    saved.write_text("$ echo hi\nhi\n")                   # Freehand journals the path of the command's output file
    journal(d, kind="tool_result", tool="bash", exit_code=0, killed=False, output=str(saved))
    if "FAILTOOL" in task:
        args = {"command": "false", "timeout_s": 10}
        emit({"type": "tool_start", "name": "bash", "args": args})
        emit({"type": "tool_end", "name": "bash", "result": "[exit 1, 0.0s]"})
    if "EDIT" in task:
        emit({"type": "context_edit", "when": "mid-turn", "before": 12, "after": 5, "tokens_before": 48210,
              "tokens_after_est": 12034, "viewed": None})
        journal(d, kind="transcript_edit", items_before=12, items_after=5, tokens_before=48210,
                tokens_after_est=12034)
    emit({"type": "model_call", "turn": 2})
    emit({"type": "text", "delta": "Done."})
    journal(d, kind="assistant", text="Hello. Done.")
    if "FAIL" in task and "FAILTOOL" not in task:
        emit({"type": "result", "status": "error", "summary": "boom"})
        return 1
    status = "stopped_max_turns" if "MAXTURNS" in task else ("replied" if resume else "done")
    emit({"type": "result", "status": status, "summary": "Hello. Done.", "session": str(d),
          "model": "fake-model-a", "usage": {"model_calls": 2, "cost_usd": 0.0123}})
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    raise SystemExit(main(sys.argv[1:]))
