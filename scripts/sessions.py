"""Session store: append-only transcripts, resumable state, parent/child links.

Layout under ~/.workbuddy/claude-gateway/:

    active.json                     -> {"session": "<id>"}
    sessions/<id>/session.json      -> mutable state (model, usage, state_card, ...)
    sessions/<id>/transcript.jsonl  -> append-only, never rewritten
    sessions/<id>/artifacts/        -> compaction input/output snapshots

Nothing is ever deleted by the tool itself; `cg session gc` is a separate,
explicit command.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts or _now()))


@dataclass
class Turn:
    role: str                 # user | assistant | system | child
    text: str
    ts: float = field(default_factory=_now)
    model: str = ""
    thinking: str = ""
    usage: dict = field(default_factory=dict)
    kind: str = "chat"        # chat | compaction | child_brief | child_result
    meta: dict = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        u = self.usage or {}
        return int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0)) + int(
            u.get("cache_read_input_tokens", 0)
        ) + int(u.get("cache_creation_input_tokens", 0))


@dataclass
class Session:
    id: str
    title: str = ""
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    strategy: str = "per_subconversation"
    model: str = ""                  # current alias
    thinking: str = ""
    parent: str | None = None        # parent session id
    children: list[str] = field(default_factory=list)
    kind: str = "root"               # root | child
    state_card: str = ""             # compressed prior-context digest
    cli_session_id: str = ""         # claude CLI session id for --resume
    turns: list[Turn] = field(default_factory=list)
    usage_total: dict = field(default_factory=dict)
    switches: int = 0
    turns_since_switch: int = 0
    compactions: int = 0
    transport: str = ""
    notes: list[str] = field(default_factory=list)

    # -- derived ---------------------------------------------------------
    @property
    def context_tokens(self) -> int:
        """Best available estimate of what the next request will re-send."""
        for turn in reversed(self.turns):
            u = turn.usage or {}
            carried = (
                int(u.get("input_tokens", 0))
                + int(u.get("cache_read_input_tokens", 0))
                + int(u.get("cache_creation_input_tokens", 0))
            )
            if carried:
                return carried
        from context import estimate_tokens  # local import: avoids a cycle

        body = (self.state_card or "") + "\n".join(t.text for t in self.turns)
        return estimate_tokens(body)

    @property
    def user_turns(self) -> int:
        return sum(1 for t in self.turns if t.role == "user")

    def add_usage(self, usage: dict) -> None:
        for k, v in (usage or {}).items():
            self.usage_total[k] = self.usage_total.get(k, 0) + int(v or 0)

    def render_context(self, keep_recent: int | None = None) -> list[dict]:
        """Messages for a stateless API call: optional state card + recent turns."""
        msgs: list[dict] = []
        turns = self.turns
        if keep_recent is not None:
            turns = turns[-keep_recent:]
        for t in turns:
            if t.role in ("user", "assistant"):
                msgs.append({"role": t.role, "content": t.text})
        return msgs


class Store:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.dir = self.home / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.active_file = self.home / "active.json"

    # -- paths -----------------------------------------------------------
    def path(self, sid: str) -> Path:
        return self.dir / sid

    # -- active pointer --------------------------------------------------
    def active_id(self) -> str | None:
        try:
            return json.loads(self.active_file.read_text(encoding="utf-8")).get("session")
        except (OSError, ValueError):
            return None

    def set_active(self, sid: str) -> None:
        self.active_file.write_text(json.dumps({"session": sid}), encoding="utf-8")

    # -- crud ------------------------------------------------------------
    def create(self, **kw) -> Session:
        sid = kw.pop("id", None) or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        s = Session(id=sid, **kw)
        (self.path(sid) / "artifacts").mkdir(parents=True, exist_ok=True)
        self.save(s)
        return s

    def load(self, sid: str | None = None) -> Session | None:
        sid = sid or self.active_id()
        if not sid:
            return None
        f = self.path(sid) / "session.json"
        if not f.is_file():
            return None
        data = json.loads(f.read_text(encoding="utf-8"))
        turns = [Turn(**t) for t in data.pop("turns", [])]
        return Session(turns=turns, **data)

    def save(self, s: Session) -> None:
        s.updated = _now()
        d = self.path(s.id)
        d.mkdir(parents=True, exist_ok=True)
        data = asdict(s)
        turns = data["turns"]
        (d / "session.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # transcript.jsonl is append-only: write only the turns not yet on disk
        tpath = d / "transcript.jsonl"
        seen = 0
        if tpath.is_file():
            with tpath.open("rb") as fh:
                seen = sum(1 for _ in fh)
        if seen < len(turns):
            with tpath.open("a", encoding="utf-8") as fh:
                for t in turns[seen:]:
                    fh.write(json.dumps(t, ensure_ascii=False) + "\n")

    def list(self, limit: int = 20) -> list[Session]:
        out: list[Session] = []
        for d in sorted(self.dir.iterdir(), reverse=True):
            if (d / "session.json").is_file():
                s = self.load(d.name)
                if s:
                    out.append(s)
            if len(out) >= limit:
                break
        return out

    def artifact(self, sid: str, name: str, content: str) -> Path:
        d = self.path(sid) / "artifacts"
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_text(content, encoding="utf-8")
        return p


def summarize_session(s: Session) -> dict:
    return {
        "id": s.id,
        "kind": s.kind,
        "parent": s.parent,
        "title": s.title or (s.turns[0].text[:40] if s.turns else ""),
        "model": s.model,
        "thinking": s.thinking,
        "turns": len(s.turns),
        "context_tokens": s.context_tokens,
        "switches": s.switches,
        "compactions": s.compactions,
        "updated": _iso(s.updated),
    }
