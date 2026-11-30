"""Resolve logical model names (fable / sonnet / opus / haiku) to the newest
concrete model the gateway currently serves.

Why: model ids carry version numbers (claude-fable-5-2) and get retired. If the
skill pinned one, every user would need a new package each time a model ships.
Instead the skill asks the gateway for its model catalogue, groups by `line`,
and takes the newest by `created_at`.

Resolution is cached on disk for `models.resolve_ttl_s` (12h default) so a
normal run costs zero extra requests. Any failure falls back to the pinned id
in the registry -- the skill never becomes unusable because discovery broke.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import cfg as cfgmod

CACHE_NAME = "models.json"


def _cache_path() -> Path:
    return cfgmod.state_home() / CACHE_NAME


def _created_key(m: dict) -> str:
    """ISO timestamps sort lexicographically; missing ones sort last."""
    return str(m.get("created_at") or "")


def _version_key(mid: str) -> tuple:
    """Fallback ordering when created_at is absent: claude-fable-5-2 -> (5, 2)."""
    nums = [n for n in re.findall(r"\d+", mid or "") if len(n) <= 3]
    return tuple(int(n) for n in nums)


def pick_latest(models: list[dict], alias: str, spec: dict) -> dict | None:
    """Newest live model for a logical alias."""
    if not models:
        return None

    line = spec.get("line") or alias
    cands = [m for m in models if str(m.get("line", "")).lower() == line.lower()]

    if not cands:
        pattern = spec.get("match") or rf"^claude-{re.escape(line)}-"
        rx = re.compile(pattern)
        cands = [m for m in models if rx.search(m.get("id", ""))]

    if not cands:
        return None

    dated = [m for m in cands if _created_key(m)]
    pool = dated or cands
    pool.sort(key=lambda m: (_created_key(m), _version_key(m.get("id", ""))), reverse=True)
    return pool[0]


def load_cache(max_age_s: int) -> dict | None:
    path = _cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - float(data.get("ts", 0)) > max_age_s:
        return None
    return data


def save_cache(models: list[dict]) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ts": time.time(), "models": models},
                               ensure_ascii=False), encoding="utf-8")


def apply(models: list[dict], cfg: dict) -> dict:
    """Map every alias in the registry to its newest concrete model."""
    resolved: dict[str, dict] = {}
    for alias, spec in cfg["models"]["registry"].items():
        best = pick_latest(models, alias, spec)
        if not best:
            continue
        entry = {"id": best["id"]}
        if best.get("max_input_tokens"):
            entry["context_window"] = int(best["max_input_tokens"])
        if best.get("max_tokens"):
            entry["max_output"] = int(best["max_tokens"])
        if best.get("display_name"):
            entry["display_name"] = best["display_name"]
        resolved[alias] = entry
        cfgmod.set_resolved(alias, entry)
    return resolved


def refresh(cfg: dict, backend, *, force: bool = False, log=None) -> dict:
    """Populate cfg overrides from the live catalogue. Never raises."""
    if cfg["models"].get("resolve", "latest") != "latest":
        return {}
    ttl = int(cfg["models"].get("resolve_ttl_s", 43_200))

    cached = None if force else load_cache(ttl)
    if cached and cached.get("resolved"):
        for alias, entry in cached["resolved"].items():
            cfgmod.set_resolved(alias, entry)
        return cached["resolved"]

    try:
        models = backend.list_models()
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"[models] 取模型列表失败，沿用内置版本：{type(exc).__name__}: {exc}")
        # stale cache is still better than nothing
        stale = load_cache(10 ** 9)
        if stale and stale.get("resolved"):
            for alias, entry in stale["resolved"].items():
                cfgmod.set_resolved(alias, entry)
            return stale["resolved"]
        return {}

    resolved = apply(models, cfg)
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ts": time.time(), "models": models,
                                    "resolved": resolved}, ensure_ascii=False),
                        encoding="utf-8")
    except OSError:
        pass

    if log:
        summary = ", ".join(f"{a}->{v['id']}" for a, v in resolved.items())
        log(f"[models] {summary}")
    return resolved


def describe(cfg: dict) -> list[str]:
    """Human-readable alias -> id lines (for `cg models`)."""
    out = []
    for alias in cfg["models"]["registry"]:
        out.append(f"{alias:<8} -> {cfgmod.model_ref(cfg, alias)}")
    return out
