from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

FAKE = Path(__file__).with_name("fake_freehand.py")


class FakeConn:
    """Collects what the agent sends to the client."""

    def __init__(self) -> None:
        self.updates: list[tuple[str, Any]] = []

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self.updates.append((session_id, update))

    def kinds(self) -> list[str]:
        return [u.session_update for _, u in self.updates]

    def of(self, kind: str) -> list[Any]:
        return [u for _, u in self.updates if u.session_update == kind]

    def message_text(self) -> str:
        return "".join(u.content.text for u in self.of("agent_message_chunk"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    fh_home, acp_home, log = tmp_path / "fh-home", tmp_path / "acp-home", tmp_path / "calls.jsonl"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setenv("FREEHAND_ACP_HOME", str(acp_home))
    monkeypatch.setenv("FAKE_FH_LOG", str(log))
    monkeypatch.setenv("FREEHAND_ACP_MODE", "headless")
    monkeypatch.setenv("FREEHAND_ACP_FREEHAND", f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))}")
    return {"fh_home": fh_home, "acp_home": acp_home, "log": log, "work": work}


@pytest.fixture
def conn() -> FakeConn:
    return FakeConn()
