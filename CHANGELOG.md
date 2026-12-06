# Changelog

## 0.1.0 (unreleased)

First version.

- ACP v1 agent over stdio that runs `freehand -p - --json` per prompt and `--resume`s the session afterwards.
- Streamed replies and reasoning; each command as an `execute` tool call titled with the command, with its output in
  a terminal view for clients that render the `_meta.terminal_*` extension (Zed) and its exit status; context and cost as `usage_update`; the model's own context edits as
  `compaction_update` (or a short thread entry for clients without it).
- Cancellation through SIGINT, so Freehand closes the turn as if the person had interrupted it.
- Send Now / steering (`_session/steering`): the steered message interrupts the active turn, then runs immediately as
  the next turn.
- Model and reasoning-effort pickers (`session/set_config_option`), filled from `freehand models`.
- `session/list`, `session/load` (history replayed from Freehand's journal), `session/resume`, `session/close`,
  including sessions started in Freehand itself in the same folder.
- Windows paths from an editor on Windows translated for Freehand running in WSL.
- Terminal sign-in (`freehand-acp --login` runs `freehand login`) for clients that support it.
- Passes the mandatory and capability requirements of acp-tck v0.5.0 (protocol v1). The one advisory gap is
  ACP-SESSION-004: MCP servers configured in the editor are not passed to Freehand.
