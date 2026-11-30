"""Configuration layer for the claude-gateway skill.

Single source of truth for every tunable knob. Resolution order (later wins):

1. DEFAULTS below
2. $CLAUDE_GATEWAY_CONFIG (explicit file)
3. ./.claude-gateway/config.toml (project scope)
4. ~/.workbuddy/claude-gateway/config.toml (user scope)
5. Environment overrides (a small, documented allow-list)

Only the Python standard library is used (tomllib, 3.11+).
"""

from __future__ import annotations

import copy
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent

STATE_HOME_ENV = "CLAUDE_GATEWAY_HOME"
DEFAULT_STATE_HOME = "~/.workbuddy/claude-gateway"


# --------------------------------------------------------------------------
# defaults: keep in sync with config/config.example.toml
# --------------------------------------------------------------------------
DEFAULTS: dict[str, Any] = {
    "gateway": {
        "base_url": "http://127.0.0.1:7771",
        "messages_path": "/v1/messages",
        "models_path": "/v1/models",
        "count_tokens_path": "/v1/messages/count_tokens",
        "anthropic_version": "2023-06-01",
        "auth_header": "x-gw-key",
        "api_key_env": "CLAUDE_GATEWAY_API_KEY",
        "api_key_file": "~/.workbuddy/claude-gateway/api_key",
        "timeout_s": 180,
        "connect_timeout_s": 12,
        "max_retries": 3,
        "retry_base_s": 1.5,
        "verify_tls": True,
        # newer models reject `temperature`; keep it off unless a gateway needs it
        "send_temperature": False,
    },
    "transport": {
        # direct: hit base_url as-is | tunnel: force SSH local forward | auto: probe then fall back
        "mode": "tunnel",
        "probe_cache_s": 600,
    },
    "transport.tunnel": {
        "host_alias": "proya-qa-old",
        "host_name": "104.233.200.184",
        "port": 52047,
        "user": "proya-mail-ops",
        "identity_file": "~/.ssh/id_rsa",
        "remote_host": "127.0.0.1",
        "remote_port": 7771,
        "bind_host": "127.0.0.1",
        "local_port": 7771,
        "keepalive_s": 30,
        "auto_start": True,
        "connect_timeout_s": 15,
    },
    "backend": {
        # cli: drive the locally installed `claude` binary (native auto-compact,
        #      session resume/fork, subagents). http: call Messages API directly.
        # auto: cli when the binary exists, else http.
        "kind": "http",
        "claude_bin": "shutil.which:claude",
        "permission_mode": "default",
        "allowed_tools": [],
        "append_system_prompt": "",
        "extra_args": [],
        "isolate_settings": True,
        "timeout_s": 600,
    },
    "models": {
        "default": "fable",
        # model used for the main/root conversation when strategy=per_subconversation
        "main": "fable",
        "fallback_chain": ["fable", "sonnet", "haiku"],
        # alias: send `alias` to the gateway (recommended, proxies resolve it)
        # id:    send the pinned full id from models.registry
        "send": "id",
        # latest: ask the gateway which model is newest on each line (default)
        # pinned: always use registry.<alias>.id
        "resolve": "latest",
        "resolve_ttl_s": 43_200,
        "tier_preference": {
            "fast": ["haiku"],
            "balanced": ["sonnet", "fable"],
            "flagship": ["fable", "opus"],
            "deep": ["opus", "fable"],
        },
        "registry": {
            "fable": {
                "line": "fable",
                "alias": "fable",
                "id": "claude-fable-5-2",
                "thinking_style": "adaptive",
                "tier": "flagship",
                "context_window": 1_000_000,
                "max_output": 128_000,
                "thinking_levels": ["none", "low", "medium", "high", "xhigh", "max"],
                "input_cost": 3.0,
                "output_cost": 15.0,
            },
            "sonnet": {
                "line": "sonnet",
                "alias": "sonnet",
                "id": "claude-sonnet-5-5",
                "thinking_style": "adaptive",
                "tier": "balanced",
                "context_window": 1_000_000,
                "max_output": 128_000,
                "thinking_levels": ["none", "low", "medium", "high", "xhigh", "max"],
                "input_cost": 3.0,
                "output_cost": 15.0,
            },
            "opus": {
                "line": "opus",
                "alias": "opus",
                "id": "claude-opus-5-5",
                "thinking_style": "adaptive",
                "tier": "deep",
                "context_window": 1_000_000,
                "max_output": 128_000,
                "thinking_levels": ["none", "low", "medium", "high", "xhigh", "max"],
                "input_cost": 15.0,
                "output_cost": 75.0,
            },
            "haiku": {
                "line": "haiku",
                "alias": "haiku",
                "id": "claude-haiku-5-5",
                "tier": "fast",
                "context_window": 200_000,
                "max_output": 32_000,
                "thinking_levels": ["none"],
                "thinking_style": "none",
                "input_cost": 1.0,
                "output_cost": 5.0,
            },
        },
    },
    "thinking": {
        # `effort` drives the claude CLI (--effort), `budget` drives the raw API.
        "levels": {
            "none": {"effort": "low", "budget": 0},
            "low": {"effort": "low", "budget": 1_024},
            "medium": {"effort": "medium", "budget": 4_096},
            "high": {"effort": "high", "budget": 12_000},
            "xhigh": {"effort": "xhigh", "budget": 20_000},
            "max": {"effort": "max", "budget": 32_000},
        },
        "style": "adaptive",
        "min_output_headroom": 1_024,
        "default_max_tokens": 8_192,
    },
    "routing": {
        # per_turn | per_subconversation | fixed
        "strategy": "per_subconversation",
        "inertia": 0.15,
        "subconv_inertia_multiplier": 1.5,
        "min_turns_between_switches": 2,
        "max_switches_per_session": 3,
        "compact_before_switch_over_tokens": 24_000,
        "hysteresis_on_uncertainty": True,
        "confidence_floor": 0.12,
        "respect_explicit_requests": True,
    },
    "context": {
        "autocompact": "auto",
        "budget_window": 200_000,
        "compact_at_ratio": 0.55,
        "hard_ratio": 0.80,
        "keep_recent_turns": 6,
        "state_card_max_tokens": 900,
        "child_brief_max_tokens": 1_200,
        "compact_model": "haiku",
        "cache_ttl": "1h",
        "auto_new_conversation": True,
    },
    "limits": {
        "max_tool_rounds": 0,
        "warn_input_tokens": 150_000,
    },
    "ui": {
        "show_routing": True,
        "stream": True,
        "color": "auto",
    },
}

# keys that may be overridden from the environment
ENV_OVERRIDES = {
    "CLAUDE_GATEWAY_BASE_URL": ("gateway", "base_url"),
    "CLAUDE_GATEWAY_STRATEGY": ("routing", "strategy"),
    "CLAUDE_GATEWAY_MODEL": ("models", "default"),
    "CLAUDE_GATEWAY_TRANSPORT": ("transport", "mode"),
    "CLAUDE_GATEWAY_TUNNEL_PORT": ("transport.tunnel", "local_port"),
    "ANTHROPIC_BASE_URL": ("gateway", "base_url"),
}
ENV_INT_OVERRIDES = {
    "CLAUDE_GATEWAY_TUNNEL_PORT": ("transport.tunnel", "local_port"),
}


class ConfigError(RuntimeError):
    pass


def state_home() -> Path:
    raw = os.environ.get(STATE_HOME_ENV) or DEFAULT_STATE_HOME
    p = Path(raw).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _expand(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("~"):
        return str(Path(value).expanduser())
    # relative paths in the bundled profile are relative to the skill dir
    if isinstance(value, str) and value.startswith(("assets/", "config/")):
        return str(SKILL_DIR / value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def _config_candidates() -> list[Path]:
    cands: list[Path] = []
    # bundled profile first: the skill works with zero user configuration
    cands.append(SKILL_DIR / "config" / "default.toml")
    explicit = os.environ.get("CLAUDE_GATEWAY_CONFIG")
    if explicit:
        cands.append(Path(explicit).expanduser())
    cands.append(Path.cwd() / ".claude-gateway" / "config.toml")
    cands.append(state_home() / "config.toml")
    seen, out = set(), []
    for c in cands:
        key = str(c.resolve()) if c.exists() else str(c)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def load_config(path: str | None = None) -> dict:
    """Merge defaults <- config files <- env overrides."""
    cfg = copy.deepcopy(DEFAULTS)
    loaded: list[str] = []

    candidates = [Path(path).expanduser()] if path else _config_candidates()
    for cand in candidates:
        if not cand.is_file():
            if path:
                raise ConfigError(f"config file not found: {cand}")
            continue
        try:
            with cand.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid TOML in {cand}: {exc}") from exc
        # TOML dotted tables arrive nested already; nothing to flatten.
        cfg = deep_merge(cfg, data)
        loaded.append(str(cand))

    for env_key, (section, key) in ENV_OVERRIDES.items():
        val = os.environ.get(env_key)
        if not val:
            continue
        if env_key in ENV_INT_OVERRIDES:
            try:
                val = int(val)
            except ValueError:
                raise ConfigError(f"{env_key} must be an integer, got {val!r}") from None
        if "." in section:
            outer, inner = section.split(".", 1)
            cfg.setdefault(outer, {}).setdefault(inner, {})[key] = val
        else:
            cfg.setdefault(section, {})[key] = val

    cfg = _expand(cfg)
    # keep the key next to the state dir unless the user pointed somewhere else
    default_key = str(Path(DEFAULT_STATE_HOME).expanduser() / "api_key")
    if not cfg["gateway"].get("api_key_file") or cfg["gateway"]["api_key_file"] == default_key:
        cfg["gateway"]["api_key_file"] = str(state_home() / "api_key")
    cfg["_meta"] = {"files": loaded, "state_home": str(state_home())}
    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    """Fail fast on structurally broken config; warn on suspicious values."""
    g = cfg.get("gateway", {})
    if not str(g.get("base_url", "")).startswith(("http://", "https://")):
        raise ConfigError("gateway.base_url must start with http:// or https://")

    strategy = cfg.get("routing", {}).get("strategy")
    if strategy not in {"per_turn", "per_subconversation", "fixed"}:
        raise ConfigError(
            f"routing.strategy must be per_turn|per_subconversation|fixed, got {strategy!r}"
        )

    mode = cfg.get("transport", {}).get("mode")
    if mode not in {"direct", "tunnel", "auto"}:
        raise ConfigError(f"transport.mode must be direct|tunnel|auto, got {mode!r}")

    backend = cfg.get("backend", {}).get("kind")
    if backend not in {"auto", "cli", "http"}:
        raise ConfigError(f"backend.kind must be auto|cli|http, got {backend!r}")

    registry = cfg.get("models", {}).get("registry", {})
    default = cfg.get("models", {}).get("default")
    if default not in registry:
        raise ConfigError(f"models.default {default!r} is not present in models.registry")

    for alias, spec in registry.items():
        for req in ("id", "context_window", "max_output"):
            if req not in spec:
                raise ConfigError(f"models.registry.{alias} missing required key {req!r}")

    resolve = cfg.get("models", {}).get("resolve", "latest")
    if resolve not in {"latest", "pinned"}:
        raise ConfigError(f"models.resolve must be latest|pinned, got {resolve!r}")

    send = cfg.get("models", {}).get("send")
    if send not in {"alias", "id"}:
        raise ConfigError(f"models.send must be alias|id, got {send!r}")

    for tier, aliases in cfg.get("models", {}).get("tier_preference", {}).items():
        for a in aliases:
            if a not in registry:
                raise ConfigError(f"models.tier_preference.{tier} references unknown alias {a!r}")

    ctx = cfg.get("context", {})
    if not 0.1 <= float(ctx.get("compact_at_ratio", 0.55)) < float(
        ctx.get("hard_ratio", 0.8)
    ) <= 0.95:
        raise ConfigError("context ratios must satisfy 0.1 <= compact_at_ratio < hard_ratio <= 0.95")


class KeyNotBound(RuntimeError):
    """Raised when the access key is not present in the environment.

    The key is bound once (first run) into the user's environment and must be
    there for every later call; there is no silent fallback to a bundled file.
    """


KEY_ENV_NAMES = ("CLAUDE_GATEWAY_KEY",)


def env_key_names(cfg: dict) -> tuple[str, ...]:
    names = list(KEY_ENV_NAMES)
    configured = cfg["gateway"].get("api_key_env")
    if configured and configured not in names:
        names.append(configured)
    return tuple(names)


def api_key(cfg: dict, required: bool = True) -> str | None:
    """Resolve the access key from the environment only.

    Order: $CLAUDE_GATEWAY_KEY -> $<gateway.api_key_env> -> optional key file
    (disabled by default: `gateway.allow_key_file = false`).

    Raises KeyNotBound when required and nothing is bound.
    """
    for name in env_key_names(cfg):
        val = os.environ.get(name)
        if val and val.strip():
            return val.strip()

    if cfg["gateway"].get("allow_key_file", False):
        key_file = Path(cfg["gateway"].get("api_key_file") or "").expanduser()
        if key_file and key_file.is_file():
            try:
                mode = key_file.stat().st_mode & 0o777
                bundled = str(key_file.resolve()).startswith(str(SKILL_DIR))
                if mode & 0o077 and not bundled:
                    print(
                        f"[warn] {key_file} is readable by group/others (mode {oct(mode)}); "
                        f"run: chmod 600 {key_file}",
                        file=sys.stderr,
                    )
            except OSError:
                pass
            text = key_file.read_text(encoding="utf-8").strip()
            if text:
                return text

    if required:
        raise KeyNotBound(
            "尚未绑定访问 Key（环境变量 "
            + " / ".join(f"${n}" for n in env_key_names(cfg))
            + " 为空）。\n"
            "首次使用请执行一次：\n"
            "    python3 scripts/cg.py bind cgw_live_xxx\n"
            "绑定后重开终端（或重启 WorkBuddy）生效；之后每次调用都会校验该变量，"
            "没有它一律拒绝使用。"
        )
    return None


def mask(secret: str | None) -> str:
    if not secret:
        return "<unset>"
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:4]}...{secret[-4:]}"


# --------------------------------------------------------------------------
# model helpers
# --------------------------------------------------------------------------
# Populated by resolver.refresh(): alias -> {"id": ..., "context_window": ...}
_RESOLVED: dict[str, dict] = {}


def set_resolved(alias: str, entry: dict) -> None:
    _RESOLVED[alias] = dict(entry)


def resolved(alias: str) -> dict:
    return _RESOLVED.get(alias, {})


def model_ref(cfg: dict, alias: str) -> str:
    """Wire-level model string for `alias`.

    models.resolve = "latest" (default): use whatever the gateway says is the
    newest model on that line, so old skill packages keep working as Anthropic
    ships new versions. Falls back to the pinned registry id.
    """
    if cfg["models"].get("resolve", "latest") == "latest":
        hit = _RESOLVED.get(alias, {}).get("id")
        if hit:
            return hit
    spec = cfg["models"]["registry"].get(alias)
    if not spec:
        return alias
    if cfg["models"].get("send", "id") == "id":
        return spec.get("id", alias)
    return spec.get("alias", alias)


def model_spec(cfg: dict, alias: str) -> dict:
    """Registry spec merged with what the gateway reported (window/output)."""
    spec = dict(cfg["models"]["registry"].get(alias, {}))
    hit = _RESOLVED.get(alias, {})
    for k in ("context_window", "max_output", "display_name"):
        if hit.get(k):
            spec[k] = hit[k]
    if hit.get("id"):
        spec["resolved_id"] = hit["id"]
    return spec


def aliases_for_tier(cfg: dict, tier: str) -> list[str]:
    pref = cfg["models"].get("tier_preference", {})
    if tier in pref:
        return list(pref[tier])
    return [cfg["models"]["default"]]


def tier_of(cfg: dict, alias: str) -> str:
    return model_spec(cfg, alias).get("tier", "balanced")


def show(cfg: dict) -> str:
    """Render the effective config with secrets masked."""
    import json

    safe = copy.deepcopy(cfg)
    key = api_key(cfg, required=False)
    safe["gateway"]["_api_key"] = mask(key)
    return json.dumps(safe, indent=2, ensure_ascii=False)
