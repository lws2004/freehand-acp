# Changelog

## 0.2.0

Daemon transport by default, queued turns, resilient streams and per-model efforts.

- List sessions 50 at a time with `next_cursor`, and rescan Freehand's own sessions at most every 5 seconds.
- Refresh the model list in the background after 5 minutes; a failed refresh keeps the list already shown.
- Escape a file path inside a `<file path="…">` block; drop an unused session field and tidy imports.
- Answer every queued prompt, including when the running turn fails, and return the running prompt's own stop
  reason instead of a blanket `end_turn`; a turn stopped by steering still reports `end_turn`.
- Persist a daemon event's replay cursor once per event instead of once for its id line and again for the event.
- Run the test suite in parallel (`pytest-xdist`); a fake slow command waits 3s instead of 30s.
- Reconnect the daemon event stream with backoff and a limit, and retry a stream that never opened: a server
  that keeps recycling, or is not back yet, ends the turn with an error instead of looping.
- Offer only the reasoning efforts the current model takes, read from Freehand's `models.json` (as
  `freehand --effort` does), instead of always listing low/medium/high/xhigh/max.
- Make the resident Web/daemon transport the default; set `FREEHAND_ACP_MODE=headless` to opt into one process per prompt.
- Archive daemon-created sessions in Freehand's Web/UI list so they stay searchable without filling the sidebar.
- Send ACP image blocks as native Web API attachments in daemon mode; headless mode keeps path-based image delivery.
- Fix stop/steering in daemon mode: cancellation now ends the event stream immediately instead of waiting on a
  blocked SSE reader.
- Prompt and steering both queue while a turn is running, like pi-acp; explicit `session/cancel` clears ordinary
  queued prompts. Steering outcomes: `{"outcome":"queued"}` by default, `{"outcome":"injected"}` with
  `interrupt: true` (OpenIDEA Stop+Send Now, not Freehand's mid-turn `steer` which needs a live WebSocket channel).

## 0.1.0

First version.

- ACP v1 agent over stdio that runs `freehand -p - --json` per prompt and `--resume`s the session afterwards.
- Streamed replies and reasoning; each command as an `execute` tool call titled with the command, with its output in
  a terminal view for clients that render the `_meta.terminal_*` extension (Zed) and its exit status; context and cost as `usage_update`; the model's own context edits as
  `compaction_update` (or a short thread entry for clients without it).
- Cancellation through SIGINT, so Freehand closes the turn as if the person had interrupted it.
- Send Now / steering (`_session/steering`): the steered message interrupts the active turn, then runs immediately as
  the next turn.
- Model and reasoning-effort pickers (`session/set_config_option`), filled from `freehand models`; the efforts
  include `none` (thinking off), which Freehand 0.1.4 added. Freehand refuses a new session's run with an effort the
  model does not take, and the prompt fails with its explanation.
- `session/list`, `session/load` (history replayed from Freehand's journal), `session/resume`, `session/close`,
  including sessions started in Freehand itself in the same folder.
- Windows paths from an editor on Windows translated for Freehand running in WSL.
- Terminal sign-in (`freehand-acp --login` runs `freehand login`) for clients that support it.
- A prompt to a session another Freehand process is running (a terminal, the browser, another editor window) fails
  with `-32000` "Session is running in another Freehand process; the prompt was not sent." instead of Freehand's
  traceback; both the traceback of Freehand 0.1.4 and a `result` line (microsoft/FreeHand#427) are recognised.
- CI also runs a smoke test against the real Freehand with a scripted model service (`tests/upstream/smoke.py`):
  the PyPI release on every push and pull request, and Freehand's `main` daily.
- Passes the mandatory and capability requirements of acp-tck v0.5.0 (protocol v1). The one advisory gap is
  ACP-SESSION-004: MCP servers configured in the editor are not passed to Freehand.
