"""Backends: one interface, two implementations.

* CliBackend  -- drives the locally installed `claude` binary with
                 ANTHROPIC_BASE_URL pointed at the gateway. Gives native
                 auto-compaction (--autocompact), session resume/fork
                 (--resume/--fork-session), effort control (--effort) and
                 subagents, i.e. the heavy lifting for free.
* HttpBackend -- calls the Messages API directly. Works without the CLI and is
                 what the skill uses for cheap classifier/compaction calls when
                 a raw token budget matters.

Both return the same Result, so callers never branch on transport.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import cfg as cfgmod
import transport


@dataclass
class Result:
    text: str
    model: str = ""
    usage: dict = field(default_factory=dict)
    session_id: str = ""
    cost_usd: float = 0.0
    backend: str = ""
    raw: dict = field(default_factory=dict)
    latency_s: float = 0.0


class BackendError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# CLI backend
# --------------------------------------------------------------------------
READ_ONLY_DENY = [
    "Bash", "Edit", "Write", "NotebookEdit", "MultiEdit", "Task", "KillShell",
]


class CliBackend:
    name = "cli"

    def __init__(self, cfg: dict, base_url: str, api_key: str, log=None):
        self.cfg = cfg
        self.base = base_url
        self.key = api_key
        self.log = log or (lambda *a, **k: None)
        self.bin = self._find_bin()

    def _find_bin(self) -> str:
        raw = self.cfg["backend"].get("claude_bin", "claude")
        if raw.startswith("shutil.which:"):
            found = shutil.which(raw.split(":", 1)[1])
        else:
            found = raw if Path(raw).is_file() else shutil.which(raw)
        if not found:
            raise BackendError(
                "claude CLI not found. Install Claude Code or set backend.kind='http'."
            )
        return found

    @staticmethod
    def available(cfg: dict) -> bool:
        raw = cfg["backend"].get("claude_bin", "claude")
        name = raw.split(":", 1)[1] if raw.startswith("shutil.which:") else raw
        return bool(shutil.which(name) or Path(name).is_file())

    # -- env --------------------------------------------------------------
    def _env(self, model_alias: str) -> dict:
        g = self.cfg["gateway"]
        env = os.environ.copy()
        env["ANTHROPIC_BASE_URL"] = self.base
        env["ANTHROPIC_AUTH_TOKEN"] = self.key
        env.pop("ANTHROPIC_API_KEY", None)
        env["ANTHROPIC_MODEL"] = cfgmod.model_ref(self.cfg, model_alias)
        fast = self.cfg["models"].get("tier_preference", {}).get("fast", ["haiku"])[0]
        env["ANTHROPIC_SMALL_FAST_MODEL"] = cfgmod.model_ref(self.cfg, fast)
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        env["DISABLE_TELEMETRY"] = "1"
        env["CLAUDE_CODE_DISABLE_TELEMETRY"] = "1"
        window = str(self.cfg["context"].get("autocompact") or "auto")
        if window and window != "auto":
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = window
        if g.get("verify_tls") is False:
            env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"
        return env

    # -- args -------------------------------------------------------------
    def _args(self, model_alias: str, thinking: str, *, system: str,
              resume: str | None, fork: bool, allow_tools: bool,
              max_turns: int | None, json_out: bool) -> list[str]:
        b = self.cfg["backend"]
        effort = self.cfg["thinking"]["levels"].get(thinking, {}).get("effort", "medium")
        args = [
            self.bin, "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model", cfgmod.model_ref(self.cfg, model_alias),
            "--effort", str(b.get("effort_override") or effort),
            "--autocompact", str(self.cfg["context"].get("autocompact") or "auto"),
            "--permission-mode", str(b.get("permission_mode", "default")),
        ]
        if system:
            args += ["--append-system-prompt", system]
        if resume:
            args += ["--resume", resume]
            if fork:
                args.append("--fork-session")
        if not allow_tools:
            args += ["--disallowedTools", " ".join(READ_ONLY_DENY)]
        elif b.get("allowed_tools"):
            args += ["--allowedTools", " ".join(b["allowed_tools"])]
        if max_turns:
            args += ["--max-turns", str(max_turns)]
        args += list(b.get("extra_args") or [])
        return args

    # -- run --------------------------------------------------------------
    def complete(self, *, model: str, system: str, prompt: str,
                 max_tokens: int | None = None, thinking: str = "medium",
                 resume: str | None = None, fork: bool = False,
                 allow_tools: bool = True, max_turns: int | None = None,
                 history: list[dict] | None = None, on_text=None) -> Result:
        started = time.time()
        args = self._args(model, thinking, system=system, resume=resume, fork=fork,
                          allow_tools=allow_tools, max_turns=max_turns, json_out=True)
        if not resume and history:
            # No CLI-side session to resume: fold the visible history into the
            # prompt so the model still sees the conversation.
            rendered = "\n\n".join(
                f"[{m['role']}]\n{m['content']}" for m in history[-12:]
            )
            prompt = f"<conversation_history>\n{rendered}\n</conversation_history>\n\n{prompt}"
        timeout = float(self.cfg["backend"].get("timeout_s", 600))
        proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=self._env(model), text=True,
            bufsize=1, cwd=os.getcwd(),
        )
        try:
            if proc.stdin:
                proc.stdin.write(prompt)
                proc.stdin.close()
            text_parts: list[str] = []
            final: dict = {}
            session_id = ""
            deadline = started + timeout
            for line in proc.stdout:  # type: ignore[union-attr]
                if time.time() > deadline:
                    proc.kill()
                    raise BackendError(f"claude CLI exceeded {timeout:.0f}s")
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "system" and ev.get("subtype") == "init":
                    session_id = ev.get("session_id", session_id)
                elif etype == "stream_event":
                    inner = ev.get("event", {})
                    if inner.get("type") == "content_block_delta":
                        d = inner.get("delta", {})
                        if d.get("type") == "text_delta":
                            text_parts.append(d.get("text", ""))
                            if on_text:
                                on_text(d.get("text", ""))
                elif etype == "assistant":
                    session_id = ev.get("session_id", session_id)
                    for block in ev.get("message", {}).get("content", []) or []:
                        if block.get("type") == "text" and not text_parts:
                            # no partial stream: fall back to whole blocks
                            text_parts.append(block.get("text", ""))
                elif etype == "result":
                    final = ev
                    session_id = ev.get("session_id", session_id)
            stderr = (proc.stderr.read() if proc.stderr else "") or ""
            code = proc.wait()
        finally:
            for fh in (proc.stdout, proc.stderr):
                try:
                    fh and fh.close()
                except Exception:
                    pass

        if code != 0:
            raise BackendError(
                f"claude CLI exited {code}: {stderr.strip()[:600] or '(no stderr)'}"
            )
        if final.get("is_error"):
            raise BackendError(f"claude CLI reported error: {final.get('result', '')[:400]}")

        text = "".join(text_parts) or str(final.get("result") or "")
        return Result(
            text=text.strip(),
            model=final.get("model") or cfgmod.model_ref(self.cfg, model),
            usage=_norm_usage(final.get("usage") or {}),
            session_id=session_id,
            cost_usd=float(final.get("total_cost_usd") or 0.0),
            backend="cli",
            raw={"subtype": final.get("subtype"), "num_turns": final.get("num_turns")},
            latency_s=time.time() - started,
        )

    def list_models(self) -> list[dict]:
        """The CLI has no model listing; ask the gateway directly."""
        client = transport.Client(self.cfg, self.base, self.key, log=self.log)
        return client.list_models()


# --------------------------------------------------------------------------
# HTTP backend
# --------------------------------------------------------------------------
class HttpBackend:
    name = "http"

    def __init__(self, cfg: dict, base_url: str, api_key: str, log=None):
        self.cfg = cfg
        self.client = transport.Client(cfg, base_url, api_key, log=log or (lambda *a, **k: None))

    @staticmethod
    def available(cfg: dict) -> bool:
        return True

    def complete(self, *, model: str, system: str, prompt: str,
                 max_tokens: int | None = None, thinking: str = "medium",
                 resume: str | None = None, fork: bool = False,
                 allow_tools: bool = True, max_turns: int | None = None,
                 history: list[dict] | None = None, on_text=None) -> Result:
        spec = cfgmod.model_spec(self.cfg, model)
        limit = int(spec.get("max_output", 32_000))
        max_tokens = min(max_tokens or self.cfg["thinking"].get("default_max_tokens", 8192), limit)
        messages: list[dict] = list(history or [])
        messages.append({"role": "user", "content": prompt})
        # the Messages API requires alternating roles starting with user
        messages = _sanitize_messages(messages)
        payload: dict = {
            "model": cfgmod.model_ref(self.cfg, model),
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if system:
            payload["system"] = [{
                "type": "text", "text": system,
                "cache_control": {"type": "ephemeral"},
            }]
        self._apply_thinking(payload, spec, thinking, max_tokens)
        # `temperature` is deprecated on newer models; only send it when asked
        if self.cfg["gateway"].get("send_temperature", False):
            payload["temperature"] = 1.0 if payload.get("thinking") else 0.7

        if on_text:
            payload["__on_text__"] = on_text
        for attempt in range(3):
            try:
                r = self.client.create_message(payload, stream=bool(on_text))
                break
            except transport.GatewayError as exc:
                msg = (exc.body or str(exc)).lower()
                if "temperature" in msg:      # newer models dropped the param
                    payload.pop("temperature", None)
                    self.cfg["gateway"]["send_temperature"] = False
                    continue
                if "adaptive" in msg:         # gateway wants the new thinking API
                    payload.pop("thinking", None)
                    payload["thinking"] = {"type": "adaptive"}
                    payload["output_config"] = {
                        "effort": self._effort_for(thinking, spec)}
                    continue
                if "budget_tokens" in msg or "thinking.type" in msg:
                    style = spec.get("thinking_style", "adaptive")
                    spec["thinking_style"] = "budget" if style == "adaptive" else "adaptive"
                    payload.pop("thinking", None)
                    payload.pop("output_config", None)
                    self._apply_thinking(payload, spec, thinking, max_tokens)
                    continue
                raise
        else:
            raise transport.GatewayError("thinking 参数协商失败，已尝试两种协议")

        return Result(
            text=r.text, model=r.model, usage=r.usage, backend="http",
            raw=r.raw, latency_s=r.latency_s,
        )

    # -- thinking protocol negotiation ------------------------------------
    def _effort_for(self, level: str, spec: dict) -> str:
        lv = self.cfg["thinking"]["levels"].get(level, {})
        return str(lv.get("effort", "medium"))

    def _apply_thinking(self, payload: dict, spec: dict, level: str,
                        max_tokens: int) -> None:
        """Two protocol generations coexist:
        new: {"thinking": {"type": "adaptive"}, "output_config": {"effort": ...}}
        old: {"thinking": {"type": "enabled", "budget_tokens": N}}
        Pick from the registry, fall back on the other at runtime."""
        if level == "none":
            return
        budget = int(self.cfg["thinking"]["levels"].get(level, {}).get("budget", 0))
        headroom = int(self.cfg["thinking"].get("min_output_headroom", 1024))
        style = spec.get("thinking_style") or self.cfg["thinking"].get("style", "adaptive")
        if style == "adaptive":
            payload["thinking"] = {"type": "adaptive"}
            payload["output_config"] = {"effort": self._effort_for(level, spec)}
        elif budget and max_tokens > budget + headroom:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}

    def list_models(self) -> list[dict]:
        return self.client.list_models()


def _sanitize_messages(messages: list[dict]) -> list[dict]:
    """Make history acceptable to the Messages API: non-empty, starts with a
    user turn, alternating roles, no consecutive duplicates."""
    clean: list[dict] = []
    for m in messages:
        role = m.get("role")
        content = (m.get("content") or "").strip() if isinstance(m.get("content"), str) else m.get("content")
        if role not in ("user", "assistant") or content in ("", None, []):
            continue
        if clean and clean[-1]["role"] == role:
            if isinstance(content, str) and isinstance(clean[-1]["content"], str):
                clean[-1]["content"] += "\n\n" + content
            continue
        clean.append({"role": role, "content": content})
    if not clean or clean[0]["role"] != "user":
        clean.insert(0, {"role": "user", "content": "(继续上文)"})
    if clean[-1]["role"] != "user":
        clean.append({"role": "user", "content": "(继续)"})
    return clean


def _norm_usage(u: dict) -> dict:
    return {
        "input_tokens": int(u.get("input_tokens", 0) or 0),
        "output_tokens": int(u.get("output_tokens", 0) or 0),
        "cache_read_input_tokens": int(u.get("cache_read_input_tokens", 0) or 0),
        "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens", 0) or 0),
    }


def make_backend(cfg: dict, base_url: str, api_key: str, log=None,
                 prefer: str | None = None):
    kind = prefer or cfg["backend"].get("kind", "auto")
    if kind == "auto":
        kind = "cli" if CliBackend.available(cfg) else "http"
    if kind == "cli":
        return CliBackend(cfg, base_url, api_key, log=log)
    return HttpBackend(cfg, base_url, api_key, log=log)
