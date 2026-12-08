"""What the adapter remembers about an ACP session: one JSON file each under $FREEHAND_ACP_HOME/sessions.

An ACP session exists before its first prompt, while Freehand creates its session on the first run; the record ties
the two together, so the next prompt resumes the right Freehand session and `session/load` finds it later. Several
editor windows may each run an adapter, so every session has a file of its own and writes replace it atomically.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def home() -> Path:
    return Path(os.environ.get("FREEHAND_ACP_HOME") or (Path.home() / ".freehand-acp"))


def new_session_id() -> str:
    return "acp-" + uuid.uuid4().hex[:20]


def valid_id(session_id: str) -> bool:
    return bool(_SAFE_ID.match(session_id or ""))


@dataclass
class SessionRecord:
    id: str
    cwd: str                                   # where Freehand runs, as a local path
    client_cwd: str                            # the working directory as the client sent it
    freehand_id: str | None = None             # set by the first run
    title: str | None = None
    first_prompt: str | None = None            # Freehand keeps the first message inside task.md with its context
    model: str | None = None                   # chosen in the client; None leaves Freehand's own choice
    effort: str | None = None
    last_event_id: int | None = None         # daemon SSE replay cursor, persisted across ACP restarts
    pending_message: str | None = None       # message already sent to Freehand but not yet confirmed
    pending_images: list[dict[str, str]] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionRecord:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class Store:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or home()) / "sessions"

    def path(self, session_id: str) -> Path:
        return self.root / f"{session_id}.json"

    def get(self, session_id: str) -> SessionRecord | None:
        if not valid_id(session_id):
            return None
        try:
            return SessionRecord.from_dict(json.loads(self.path(session_id).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return None

    def save(self, record: SessionRecord) -> None:
        record.updated = time.time()
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(asdict(record), f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path(record.id))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def all(self) -> list[SessionRecord]:
        out = []
        try:
            entries = list(self.root.glob("*.json"))
        except OSError:
            return []
        for p in entries:
            record = self.get(p.stem)
            if record is not None:
                out.append(record)
        return out

    def by_freehand_id(self, freehand_id: str) -> SessionRecord | None:
        return next((r for r in self.all() if r.freehand_id == freehand_id), None)
