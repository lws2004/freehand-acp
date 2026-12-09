# Changelog

## 0.1.0 (unreleased)

First version.

- ACP v1 agent over stdio that runs `freehand -p - --json` per prompt and `--resume`s the session afterwards.
- Streamed replies and reasoning; each command as an `execute` tool call titled with the command, with its output in
  a terminal view for clients that render the `_meta.terminal_*` extension (Zed) and its exit status; context and cost as `usage_update`; the model's own context edits as
  `compaction_update` (or a short thread entry for clients without it).
- Cancellation through SIGINT, so Freehand closes the turn as if the person had interrupted it.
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
