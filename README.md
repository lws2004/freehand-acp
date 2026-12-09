# freehand-acp

Use [Freehand](https://github.com/microsoft/FreeHand) from editors that speak the
[Agent Client Protocol](https://agentclientprotocol.com/) (ACP), such as Zed.

> **Unofficial.** This is an independent adapter, not part of Freehand and not affiliated with Microsoft. It was
> written for [microsoft/FreeHand#67](https://github.com/microsoft/FreeHand/issues/67).

> **Freehand now has its own ACP agent.** Since Freehand 0.1.4, `freehand acp` speaks ACP directly; see Freehand's
> [ACP guide](https://github.com/microsoft/FreeHand/blob/main/docs/acp.md). Start there. This adapter takes another
> route (Freehand's headless mode, one run per prompt) and, as of Freehand 0.1.4, offers a few things the built-in
> agent does not: model and reasoning-effort pickers in the editor, a session list (including sessions started in
> Freehand's terminal or browser interface), the context meter, and the Windows paths an editor on Windows sends,
> translated for Freehand in WSL. The built-in agent, for its part, shows command output while a command runs and
> gives Freehand the MCP servers the editor supplies; this adapter does neither.

The editor starts `freehand-acp` and talks ACP to it. For each prompt the adapter runs Freehand's own headless mode,
`freehand -p - --json` (with `--resume` after the first prompt), and turns the events Freehand prints into what the
editor shows: the streamed reply, the model's reasoning, each command with its output, the context meter, and the
moments the model edits its own context. Freehand itself is not changed or imported.

## What you get

| In the editor | From Freehand |
|---|---|
| Streamed reply and reasoning | `text` and `reasoning` events |
| Each command as an `execute` tool call showing the command, its output in a terminal view (clients that support the `_meta.terminal_*` extension, such as Zed) or a code block, and its status | `tool_start` / `tool_end` (`[exit N]`, `[killed …]`) |
| Context used, window size and cost | the session's meter (`usage_update`) |
| "The model edited its own context (~48.2K → ~12.0K tokens, 12 → 5 items)" | `context_edit`, as `compaction_update` when the editor supports it, else a short entry in the thread |
| Stop | SIGINT to Freehand, which interrupts the turn as a person would and keeps the session consistent |
| Model and reasoning effort pickers | `--model` / `--effort` for the next runs (`Default` leaves Freehand's own choice) |
| Session history and reload | sessions you started here, and Freehand sessions started in the same folder from the terminal or web UI |
| Mentions (`@file`), pasted files, images | `@path` in the message, files in `<file>` blocks, images saved to a file the message names |

In keeping with Freehand's design, nothing the model sees is added by the adapter, it never asks for permission
(Freehand has no approval step), and Freehand runs its own commands rather than the editor's terminal.

## Requirements

- Freehand, installed and signed in (`freehand login`, or an API key / gateway in `~/.freehand/config.json`).
  Freehand runs on macOS and Linux; on Windows, use WSL (see below).
- Python 3.10 or later, and [uv](https://docs.astral.sh/uv/) (recommended).

**Freehand has no sandbox:** the model's commands run with your permissions and nothing asks first. That stays true
when an editor drives it. Read [Freehand's security notes](https://github.com/microsoft/FreeHand/blob/main/docs/security.md).

## Install

```bash
uv tool install git+https://github.com/yophon/freehand-acp
freehand-acp --version
```

## Set up your editor

### Zed (macOS, Linux)

Add a custom agent to your Zed settings:

```json
{
  "agent_servers": {
    "Freehand": {
      "type": "custom",
      "command": "freehand-acp",
      "args": []
    }
  }
}
```

Then pick **Freehand** in the agent panel's new-thread menu. If Zed cannot find the command, use the full path from
`which freehand-acp`.

### Zed on Windows, with Freehand in WSL

Install Freehand and freehand-acp inside WSL, then let Zed start the adapter through `wsl.exe`. A login shell
(`bash -lc`) gives it the same `PATH` and environment (for example an API key variable) as your WSL terminal:

```json
{
  "agent_servers": {
    "Freehand": {
      "type": "custom",
      "command": "wsl.exe",
      "args": ["-e", "bash", "-lc", "freehand-acp"]
    }
  }
}
```

The adapter translates the Windows paths the editor sends (`D:\work\app`, `file:///D:/work/app`,
`\\wsl.localhost\Ubuntu\home\me\app`) into WSL paths. Projects inside the WSL file system are much faster for Freehand
than projects on `/mnt/c` or `/mnt/d`.

### Other ACP clients

Any client that can start an ACP agent over standard input and output can run `freehand-acp` the same way.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `FREEHAND_ACP_FREEHAND` | `freehand` on `PATH` | the command that runs Freehand (a command line, split like a shell would) |
| `FREEHAND_ACP_HOME` | `~/.freehand-acp` | where the adapter keeps its session records and attachments |
| `FREEHAND_HOME` | `~/.freehand` | Freehand's own home, read for session history and usage |
| `FREEHAND_ACP_LOG` | `WARNING` | log level of the adapter's messages on standard error |

## Limitations

- **One Freehand process per prompt.** Each prompt starts `freehand -p`; resuming a session takes a moment before
  the first token.
- **Command output arrives when the command ends**, not line by line: the headless events carry the output in
  `tool_end`.
- **MCP servers configured in the editor are not passed to Freehand.** Freehand only uses servers the person adds
  to its own configuration (`freehand mcp add`), and the model reaches them through `freehand mcp` commands; the
  adapter says so once if the editor sends any.
- **The adapter needs Freehand's environment.** Freehand reads API keys from environment variables (for example
  the variable a gateway's `api_key_env` names), so the adapter must start with them: a login shell (`bash -lc`) or
  the editor's `env` setting for the agent. A gateway that gets no key may answer with an unhelpful error page.
- **Folder trust.** Like `freehand -p`, a session in a folder you have not trusted in Freehand runs without that
  folder's `AGENTS.md` and project skills; the adapter tells you once. Run `freehand` in the folder and trust it.
- **One Freehand at a time per session.** While a terminal, the browser or another editor window is running a
  session, a prompt to it here fails with "Session is running in another Freehand process" (`-32000`) and is not
  sent; send it again once the other one is done.
- The first message of a session is replayed from the adapter's own record (Freehand stores it with the environment
  block in front); later messages come from Freehand's journal.

## How it works

```
editor ──ACP (stdio)──▶ freehand-acp ──▶ freehand -p - --json [--resume ID] ──▶ model
       ◀─session/update─              ◀── one JSON event per line (schema 1)
```

- `session/new` records the folder; the Freehand session is created by the first prompt, and its ID is kept in
  `~/.freehand-acp/sessions/<acp-session>.json`.
- `session/prompt` writes the message to Freehand's standard input and translates the events as they arrive. The
  turn's stop reason comes from Freehand's `result` (`done`/`replied` → `end_turn`, `stopped_max_turns` →
  `max_turn_requests`, `context_full` → `max_tokens`, `stopped_refusal` → `refusal`).
- `session/cancel` sends SIGINT (then SIGTERM and SIGKILL if needed); Freehand exits with 130 and the turn ends as
  `cancelled`.
- `session/load` replays the user messages, replies, reasoning, commands and context edits from Freehand's journal.
- The adapter reads Freehand's session files only for display (usage, history); a missing or changed file means less
  detail, never a failed prompt.

## Status

Alpha (0.1.0), written against Freehand 0.1.1 (JSON event schema 1) and ACP protocol v1. Checked with Freehand
0.1.4 against a scripted model service: new session, a command, cancelling it, resuming, listing, loading, usage, and
the model and effort settings.

- **Unit and integration tests** run offline against a fake `freehand` (`tests/fake_freehand.py`), including a full
  ACP connection over stdio.
- **A smoke test against the real Freehand** (`tests/upstream/smoke.py`), offline with a scripted model service: two
  adapter processes as two editor windows, a command with its output and exit status, a failing command, cancelling,
  going on after it, the model and effort reaching the service, listing, loading, and a prompt while the other window
  runs the session. CI runs it against the release on PyPI on every push, and daily against Freehand's `main` too.
- **[acp-tck](https://github.com/agentclientprotocol/acp-tck) v0.5.0** (protocol v1): conformant, with every
  mandatory and capability requirement that applies passing. The one advisory requirement not met is
  ACP-SESSION-004 (connect to MCP servers sent by the client), by design; see Limitations. CI runs it on every push.
- **End to end with the real Freehand and model**, driven by the ACP Python SDK's client (`scripts/try_client.py`):
  new session, a command, cancelling a running command, resuming, listing, and loading the session in a new
  connection, with the working directory sent as a Windows path to Freehand in WSL.
- **In Zed 1.31 on Windows, with Freehand in WSL** (the `wsl.exe` setup above): a new thread, a task that edits
  files and runs tests, command output in Zed's terminal view, a resumed session, and the thread restored after
  restarting Zed. Cancelling from Zed's stop button is not confirmed yet.

## Development

```bash
uv sync
uv run pyflakes src tests scripts
uv run pytest -q
```

The tests run offline against `tests/fake_freehand.py`, a stand-in that prints scripted events. The smoke test runs
the real Freehand against a scripted model service, in a temporary `FREEHAND_HOME`, so it is free and leaves your
own Freehand settings alone:

```bash
FREEHAND_ACP_FREEHAND="$(command -v freehand)" uv run python tests/upstream/smoke.py
```

To try the adapter against the real Freehand and model (this costs what the runs cost):

```bash
uv run python scripts/try_client.py ~/some/folder "Create hello.py and run it" "cancel:20:Run sleep 120" load
```

## License

MIT
