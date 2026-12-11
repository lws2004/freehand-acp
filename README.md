# freehand-acp

Use [Freehand](https://github.com/microsoft/FreeHand) from editors and IDEs that speak the
[Agent Client Protocol](https://agentclientprotocol.com/) (ACP), such as Zed or OpenIDEA.

> **Unofficial.** This is an independent adapter, not part of Freehand and not affiliated with Microsoft. It was
> written for [microsoft/FreeHand#67](https://github.com/microsoft/FreeHand/issues/67).

The editor starts `freehand-acp` and talks ACP to it. By default the adapter bridges ACP to Freehand's local Web
service (`freehand web --background`), which keeps a resident session and streams events over local SSE. Set
`FREEHAND_ACP_MODE=headless` to run `freehand -p - --json` for each prompt instead. In either mode the adapter turns
Freehand's events into what the editor shows: the streamed reply, the model's reasoning, each command with its output,
the context meter, and the moments the model edits its own context. Freehand itself is not changed or imported.

> **Freehand now has its own ACP agent.** Since Freehand 0.1.4, `freehand acp` speaks ACP directly; see Freehand's
> [ACP guide](https://github.com/microsoft/FreeHand/blob/main/docs/acp.md). Start there if the minimum is enough.
> This adapter takes another route (a resident Web server by default, headless mode by choice) and adds what the
> built-in agent does not: model and reasoning-effort pickers in the editor, a session list (including sessions
> started in Freehand's terminal or browser interface), the context meter, Stop/Send Now, and the Windows paths an
> editor on Windows sends, translated for Freehand in WSL. The built-in agent, for its part, shows command output
> while a command runs and gives Freehand the MCP servers the editor supplies; this adapter does neither.

## What you get

| In the editor | From Freehand |
|---|---|
| Streamed reply and reasoning | `text` and `reasoning` events |
| Each command as an `execute` tool call showing the command, its output in a terminal view (clients that support the `_meta.terminal_*` extension) or a code block, and its status | `tool_start` / `tool_end` (`[exit N]`, `[killed …]`) |
| Context used, window size and cost | the session's meter (`usage_update`) |
| "The model edited its own context (~48.2K → ~12.0K tokens, 12 → 5 items)" | `context_edit`, as `compaction_update` when the editor supports it, else a short entry in the thread |
| Stop | interrupts the current turn and returns `cancelled`; daemon mode calls Freehand's interrupt API, headless mode sends SIGINT/SIGTERM/SIGKILL as needed |
| Send Now / steering | interrupts the current turn and runs the message immediately as the next turn (`_session/steering`) |
| Model and reasoning effort pickers | `--model` / `--effort` for the next runs (`Default` leaves Freehand's own choice) |
| Session history and reload | sessions you started here, and Freehand sessions started in the same folder from the terminal or web UI |
| Mentions (`@file`), pasted files, images | `@path` in the message, files in `<file>` blocks, images saved to a file the message names (sent as native attachments in daemon mode) |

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

### Zed (macOS, Linux) — example setup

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

### Zed on Windows, with Freehand in WSL — example setup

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

### Other ACP clients, including OpenIDEA

Any client that can start an ACP agent over standard input and output can run `freehand-acp` the same way. Use the
client's custom-agent or agent-server setting and point it at the `freehand-acp` executable; the Zed snippets above
show the equivalent fields.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `FREEHAND_ACP_FREEHAND` | `freehand` on `PATH` | the command that runs Freehand (a command line, split like a shell would) |
| `FREEHAND_ACP_HOME` | `~/.freehand-acp` | where the adapter keeps its session records and attachments |
| `FREEHAND_HOME` | `~/.freehand` | Freehand's own home, read for session history and usage |
| `FREEHAND_ACP_LOG` | `WARNING` | log level of the adapter's messages on standard error |
| `FREEHAND_ACP_MODE` | `daemon` | transport: `daemon`/`web`/`background` for resident Web service, `headless` for one process per prompt |

## Daemon mode (default)

By default the adapter bridges ACP to `freehand web --background` instead of starting `freehand -p --json` for every
prompt. The background server keeps Freehand's Controller alive and streams its events over local SSE; the adapter
translates those events into the same ACP updates. Images are sent through the Web API as native attachments on each
message; replay after an adapter restart does not resend the pending message.

`FREEHAND_ACP_MODE=headless` opts back into the original one-process-per-prompt transport. `daemon`, `web`, and
`background` explicitly select daemon mode. Daemon sessions are archived in Freehand's Web/UI list as soon as they
are created, so the sidebar stays uncluttered; they remain searchable in Freehand.

If Freehand asks whether a folder is trusted, daemon mode defaults to `FREEHAND_ACP_DAEMON_TRUST_MODE=session-untrusted`:
it records the folder as untrusted and continues without project-local instructions/skills/extensions. Set
`FREEHAND_ACP_DAEMON_TRUST_MODE=trust` to trust it persistently, or `ask` to fail with the original prompt.

## Limitations

- **Headless mode starts one Freehand process per prompt.** Each prompt starts `freehand -p`; resuming a session
  takes a moment before the first token. Steering interrupts the current turn and starts the steered message as the
  next `--resume` run. In the default daemon mode, steering interrupts the active resident turn and queues the next
  message on the same session.
- **Command output arrives when the command ends**, not line by line: Freehand carries the output in `tool_end`.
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
editor ──ACP (stdio)──▶ freehand-acp ──▶ Freehand (daemon Web API or headless `freehand -p`)
       ◀─session/update─              ◀── Freehand events, translated to ACP updates
```

- `session/new` records the folder; the Freehand session is created by the first prompt, and its ID is kept in
  `~/.freehand-acp/sessions/<acp-session>.json`.
- `session/prompt` sends the message through the selected transport and translates Freehand's events as they arrive.
  The turn's stop reason comes from Freehand's `result` (`done`/`replied` → `end_turn`, `stopped_max_turns` →
  `max_turn_requests`, `context_full` → `max_tokens`, `stopped_refusal` → `refusal`).
- `session/cancel` interrupts the active turn and ends it as `cancelled`. In daemon mode it calls Freehand's
  interrupt API and closes the event stream; in headless mode it sends SIGINT (then SIGTERM and SIGKILL if needed)
  to the `freehand` process.
- `_session/steering` (advertised as `_meta.steering.supported`) interrupts the active turn and runs the steered
  message immediately as the next turn; with no active turn it answers `promptRequired`.
- `session/load` replays the user messages, replies, reasoning, commands and context edits from Freehand's journal.
- The adapter reads Freehand's session files only for display (usage, history); a missing or changed file means less
  detail, never a failed prompt.

## Status

Alpha, written against Freehand 0.1.1 (JSON event schema 1) and ACP protocol v1. Checked with Freehand 0.1.4
against a scripted model service: new session, a command, cancelling it, resuming, listing, loading, usage, and the
model and effort settings.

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
  restarting Zed.
- **Stop and Send Now** were verified over the ACP `session/cancel` and `_session/steering` paths with a controlled
  daemon event stream; headless cancellation and steering are covered by offline integration tests.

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
