"""Transport layer: HTTPS calls to an Anthropic-compatible gateway, plus an
optional SSH local-forward tunnel for networks where the gateway is only
reachable from an internal jump host.

Design notes
------------
* Standard library only (http.client / ssl / subprocess).
* Every failure is raised as a typed exception so the caller can decide
  between retry, model fallback, or surfacing the problem to the user.
* A "capability probe" distinguishes a real Messages API from a web SPA that
  happens to sit on the same hostname -- the common failure mode when a
  corporate reverse proxy owns the domain.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
class GatewayError(RuntimeError):
    """Base class; `retryable` tells the client whether to back off and retry."""

    retryable = False
    status: int | None = None

    def __init__(self, message: str, *, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class AuthError(GatewayError):
    pass


class ModelUnavailable(GatewayError):
    """404/400 saying the model id does not exist -> try the fallback chain."""


class RateLimited(GatewayError):
    retryable = True


class TransientError(GatewayError):
    retryable = True


class EndpointError(GatewayError):
    """Endpoint is not a Messages API at all (HTML, 405, refused, ...)."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _join(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def _origin(url: str) -> tuple[str, str, int]:
    p = urlparse(url)
    scheme = p.scheme or "https"
    host = p.hostname or "localhost"
    port = p.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def ssl_context(cfg: dict) -> ssl.SSLContext | None:
    """TLS context honouring gateway.tls_ca_file (pinned cert) and verify_tls."""
    g = cfg.get("gateway", {})
    ca = g.get("tls_ca_file")
    if ca:
        ctx = ssl.create_default_context(cafile=str(Path(ca).expanduser()))
        ctx.check_hostname = True
        return ctx
    if g.get("verify_tls", True) is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# SSH tunnel
# --------------------------------------------------------------------------
@dataclass
class TunnelState:
    pid: int
    local_port: int
    target: str
    started_at: float
    log_path: str

    @property
    def alive(self) -> bool:
        try:
            os.kill(self.pid, 0)
            return True
        except OSError:
            return False


class Tunnel:
    """`ssh -N -L` supervisor with a pid file, health check and restart."""

    def __init__(self, cfg: dict, log=print):
        t = cfg["transport.tunnel"]
        self.cfg = t
        self.log = log
        self.state_file = Path(cfg["_meta"]["state_home"]) / "tunnel.json"
        self.local_port = int(t.get("local_port", 8787))
        self.bind_host = t.get("bind_host", "127.0.0.1")
        self.target = f"{t.get('remote_host')}:{t.get('remote_port', 443)}"

    # -- state ------------------------------------------------------------
    def read_state(self) -> TunnelState | None:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return TunnelState(**data)
        except (OSError, ValueError, TypeError):
            return None

    def _write_state(self, st: TunnelState) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(st.__dict__, indent=2), encoding="utf-8")

    # -- lifecycle --------------------------------------------------------
    def running(self) -> TunnelState | None:
        st = self.read_state()
        if st and st.alive and port_open(self.bind_host, st.local_port):
            return st
        return None

    def start(self, force: bool = False) -> TunnelState:
        if not force:
            st = self.running()
            if st:
                return st
        self.stop(quiet=True)

        cfg = self.cfg
        ssh = [
            "ssh",
            "-N",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", f"ServerAliveInterval={int(cfg.get('keepalive_s', 30))}",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            "-L", f"{self.bind_host}:{self.local_port}:{self.target}",
            "-p", str(cfg["port"]),
        ]
        identity = cfg.get("identity_file")
        if identity:
            ssh += ["-i", str(Path(identity).expanduser())]
        ssh.append(f"{cfg['user']}@{cfg['host_name']}")

        log_path = Path(self.state_file.parent) / "tunnel.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("ab")
        fh.write(f"\n=== {time.strftime('%F %T')} {' '.join(ssh)}\n".encode())
        fh.flush()

        # Detached on purpose: the CLI process exits, the tunnel must survive.
        proc = subprocess.Popen(
            ssh, stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True
        )

        deadline = time.time() + float(cfg.get("connect_timeout_s", 15))
        while time.time() < deadline:
            if port_open(self.bind_host, self.local_port):
                st = TunnelState(
                    pid=proc.pid,
                    local_port=self.local_port,
                    target=self.target,
                    started_at=time.time(),
                    log_path=str(log_path),
                )
                self._write_state(st)
                self.log(f"[tunnel] up: {self.bind_host}:{self.local_port} -> {self.target} "
                         f"(ssh pid {proc.pid})")
                return st
            if proc.poll() is not None:
                break
            time.sleep(0.25)

        tail = ""
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
        raise GatewayError(
            "SSH tunnel failed to come up. "
            f"target={cfg['user']}@{cfg['host_name']}:{cfg['port']} "
            f"-> {self.target}\n--- ssh log tail ---\n{tail.strip()}"
        )

    def stop(self, quiet: bool = False) -> None:
        st = self.read_state()
        if st and st.alive:
            try:
                os.kill(st.pid, 15)
                for _ in range(20):
                    time.sleep(0.1)
                    os.kill(st.pid, 0)
            except OSError:
                pass
            else:
                try:
                    os.kill(st.pid, 9)
                except OSError:
                    pass
            if not quiet:
                self.log(f"[tunnel] stopped (pid {st.pid})")
        try:
            self.state_file.unlink()
        except OSError:
            pass

    def status(self) -> dict:
        st = self.read_state()
        return {
            "configured_target": f"{self.cfg.get('user')}@{self.cfg.get('host_name')}:"
                                 f"{self.cfg.get('port')}",
            "forward": f"{self.bind_host}:{self.local_port} -> {self.target}",
            "pid": st.pid if st else None,
            "alive": bool(st and st.alive),
            "port_open": port_open(self.bind_host, self.local_port),
        }


# --------------------------------------------------------------------------
# capability probe
# --------------------------------------------------------------------------
PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def probe(base_url: str, cfg: dict, timeout: float = 8.0) -> dict:
    """Ask 'is there a Messages API behind this base_url?' without spending tokens.

    Returns {ok, reason, detail, status, content_type}. Cached via
    transport.probe_cache_s to keep `cg ask` fast.
    """
    import http.client

    ttl = float(cfg.get("transport", {}).get("probe_cache_s", 600))
    key = base_url
    cached = PROBE_CACHE.get(key)
    if cached and time.time() - cached[0] < ttl:
        return cached[1]

    scheme, host, port = _origin(base_url)
    path = _join(urlparse(base_url).path, cfg["gateway"]["models_path"])
    result: dict[str, Any]

    try:
        if scheme == "https":
            ctx = ssl_context(cfg) or ssl.create_default_context()
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        headers = {"accept": "application/json"}
        try:
            import cfg as _cfg  # local import: transport must not depend on cfg at import time
            token = _cfg.api_key(cfg, required=False)
            if token:
                headers[cfg["gateway"].get("auth_header", "x-api-key")] = token
        except Exception:
            pass
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read(2000)
        ctype = (resp.getheader("content-type") or "").lower()
        text = body.decode("utf-8", "replace").strip()
        jsonish = "json" in ctype or text.startswith("{")
        if jsonish:
            result = {"ok": True, "reason": "json_api", "status": resp.status,
                      "content_type": ctype, "detail": text[:200]}
        elif ("html" in ctype or text.lower().startswith("<!doctype html")) and resp.status >= 400:
            result = {"ok": False, "reason": f"html_{resp.status}",
                      "status": resp.status, "content_type": ctype,
                      "detail": "endpoint returned an HTML error page "
                                "(bad token, wrong address, or not an API)"}
        elif "html" in ctype or text.lower().startswith("<!doctype html"):
            result = {"ok": False, "reason": "web_spa",
                      "status": resp.status, "content_type": ctype,
                      "detail": "endpoint serves an HTML app, not a Messages API"}
        else:
            result = {"ok": False, "reason": f"http_{resp.status}",
                      "status": resp.status, "content_type": ctype,
                      "detail": text[:200]}
        conn.close()
    except ssl.SSLCertVerificationError as exc:
        result = {"ok": False, "reason": "tls_verify", "detail": str(exc)}
    except socket.gaierror as exc:
        result = {"ok": False, "reason": "dns", "detail": str(exc)}
    except (OSError, http.client.HTTPException) as exc:
        result = {"ok": False, "reason": "connect", "detail": f"{type(exc).__name__}: {exc}"}

    PROBE_CACHE[key] = (time.time(), result)
    return result


# --------------------------------------------------------------------------
# Messages client
# --------------------------------------------------------------------------
@dataclass
class Response:
    text: str
    model: str
    stop_reason: str | None
    thinking: str
    usage: dict
    raw: dict
    latency_s: float


class Client:
    """Thin Anthropic Messages API client with retry, fallback-friendly errors
    and SSE streaming."""

    def __init__(self, cfg: dict, base_url: str, api_key: str, log=None):
        self.cfg = cfg
        self.base = base_url.rstrip("/")
        self.api_key = api_key
        self.log = log or (lambda *a, **k: None)

    # -- low level --------------------------------------------------------
    def _headers(self, stream: bool) -> dict:
        g = self.cfg["gateway"]
        return {
            "content-type": "application/json",
            "accept": "text/event-stream" if stream else "application/json",
            g.get("auth_header", "x-api-key"): self.api_key,
            "anthropic-version": g.get("anthropic_version", "2023-06-01"),
        }

    def _connect(self, url: str):
        import http.client

        scheme, host, port = _origin(url)
        g = self.cfg["gateway"]
        timeout = float(g.get("timeout_s", 180))
        if scheme == "https":
            ctx = ssl_context(self.cfg) or ssl.create_default_context()
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    @staticmethod
    def _classify(status: int, body: str, ctype: str) -> GatewayError | None:
        if status < 400:
            return None
        low = body.lower()
        if "html" in ctype or low.lstrip().startswith("<!doctype html"):
            return EndpointError(
                f"HTTP {status} returned HTML, not JSON -- this host is not a Messages API",
                status=status, body=body[:500],
            )
        try:
            err = json.loads(body).get("error", {})
            msg = err.get("message") or body[:300]
            etype = err.get("type", "")
        except Exception:
            msg, etype = body[:300], ""
        if status in (401, 403):
            return AuthError(f"auth rejected ({status}): {msg}", status=status, body=body)
        if status in (429, 529):
            return RateLimited(f"rate limited ({status}): {msg}", status=status, body=body)
        if status >= 500:
            return TransientError(f"gateway error ({status}): {msg}", status=status, body=body)
        looks_missing = (
            etype == "not_found_error"
            or "model not found" in low
            or "model:" in low
            or "invalid model" in low
            or "no such model" in low
        )
        if status == 404 and looks_missing or looks_missing:
            return ModelUnavailable(f"model unavailable ({status}): {msg}",
                                    status=status, body=body)
        return GatewayError(f"HTTP {status}: {msg}", status=status, body=body)

    # -- public -----------------------------------------------------------
    def create_message(self, payload: dict, stream: bool = False) -> Response:
        """POST /v1/messages. Retries transient failures; raises otherwise."""
        payload = dict(payload)
        on_delta = payload.pop("__on_text__", None)
        if stream:
            # the API keys off the body flag, not the Accept header
            payload["stream"] = True
        url = _join(self.base, self.cfg["gateway"]["messages_path"])
        g = self.cfg["gateway"]
        attempts = max(1, int(g.get("max_retries", 3)))
        last: Exception | None = None

        for attempt in range(1, attempts + 1):
            started = time.time()
            try:
                if stream:
                    return self._stream(url, payload, started, on_delta)
                return self._once(url, payload, started)
            except (RateLimited, TransientError) as exc:
                last = exc
                if attempt == attempts:
                    break
                delay = self._backoff(exc, attempt, g)
                self.log(f"[retry] {exc} -- sleeping {delay:.1f}s "
                         f"(attempt {attempt}/{attempts})")
                time.sleep(delay)
            except (ConnectionResetError, TimeoutError, OSError) as exc:
                last = TransientError(f"network error: {exc}")
                if attempt == attempts:
                    break
                time.sleep(self._backoff(last, attempt, g))
        raise last or GatewayError("request failed")

    @staticmethod
    def _backoff(exc: Exception, attempt: int, g: dict) -> float:
        retry_after = None
        body = getattr(exc, "body", "") or ""
        try:
            retry_after = float(json.loads(body).get("error", {}).get("retry_after"))
        except Exception:
            retry_after = None
        base = float(g.get("retry_base_s", 1.5)) * (2 ** (attempt - 1))
        return min(30.0, retry_after if retry_after else base) + 0.15 * attempt

    def _once(self, url: str, payload: dict, started: float) -> Response:
        conn = self._connect(url)
        try:
            conn.request("POST", urlparse(url).path,
                         body=json.dumps(payload).encode(), headers=self._headers(False))
            resp = conn.getresponse()
            raw_body = resp.read().decode("utf-8", "replace")
            err = self._classify(resp.status, raw_body,
                                 (resp.getheader("content-type") or "").lower())
            if err:
                raise err
            data = json.loads(raw_body)
            return self._to_response(data, started)
        finally:
            conn.close()

    def _stream(self, url: str, payload: dict, started: float, on_delta=None) -> Response:
        conn = self._connect(url)
        text_parts: list[str] = []
        think_parts: list[str] = []
        data_acc: dict = {"usage": {}, "model": payload.get("model"), "stop_reason": None}
        try:
            conn.request("POST", urlparse(url).path,
                         body=json.dumps(payload).encode(), headers=self._headers(True))
            resp = conn.getresponse()
            if resp.status >= 400:
                body = resp.read().decode("utf-8", "replace")
                raise self._classify(resp.status, body,
                                     (resp.getheader("content-type") or "").lower()) or \
                    GatewayError(f"HTTP {resp.status}")
            for event, data in self._sse(resp):
                if event == "message_start":
                    msg = data.get("message", {})
                    data_acc["model"] = msg.get("model", data_acc["model"])
                    data_acc["usage"].update(msg.get("usage", {}) or {})
                elif event == "content_block_start":
                    block = data.get("content_block", {})
                    if block.get("type") == "thinking" and block.get("thinking"):
                        think_parts.append(block["thinking"])
                elif event == "content_block_delta":
                    delta = data.get("delta", {})
                    if delta.get("type") == "text_delta":
                        text_parts.append(delta.get("text", ""))
                        if on_delta:
                            on_delta(delta.get("text", ""))
                    elif delta.get("type") == "thinking_delta":
                        think_parts.append(delta.get("thinking", ""))
                elif event == "message_delta":
                    data_acc["usage"].update(data.get("usage", {}) or {})
                    data_acc["stop_reason"] = data.get("delta", {}).get("stop_reason")
                elif event == "error":
                    raise TransientError(f"stream error: {data}")
            return Response(
                text="".join(text_parts),
                model=data_acc.get("model") or "",
                stop_reason=data_acc.get("stop_reason"),
                thinking="".join(think_parts),
                usage=self._normalize_usage(data_acc["usage"]),
                raw=data_acc,
                latency_s=time.time() - started,
            )
        finally:
            conn.close()

    @staticmethod
    def _sse(resp) -> Iterator[tuple[str, dict]]:
        event = ""
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if not line:
                event = ""
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    yield event or "message", json.loads(data)
                except json.JSONDecodeError:
                    continue

    @staticmethod
    def _normalize_usage(usage: dict) -> dict:
        return {
            "input_tokens": int(usage.get("input_tokens", 0) or 0),
            "output_tokens": int(usage.get("output_tokens", 0) or 0),
            "cache_read_input_tokens": int(usage.get("cache_read_input_tokens", 0) or 0),
            "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens", 0) or 0),
        }

    def _to_response(self, data: dict, started: float) -> Response:
        text, think = [], []
        for block in data.get("content", []) or []:
            if block.get("type") == "text":
                text.append(block.get("text", ""))
            elif block.get("type") == "thinking":
                think.append(block.get("thinking", ""))
        return Response(
            text="".join(text),
            model=data.get("model", ""),
            stop_reason=data.get("stop_reason"),
            thinking="".join(think),
            usage=self._normalize_usage(data.get("usage", {}) or {}),
            raw=data,
            latency_s=time.time() - started,
        )

    def list_models(self) -> list[dict]:
        url = _join(self.base, self.cfg["gateway"]["models_path"])
        conn = self._connect(url)
        try:
            conn.request("GET", urlparse(url).path, headers=self._headers(False))
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            err = self._classify(resp.status, body,
                                 (resp.getheader("content-type") or "").lower())
            if err:
                raise err
            data = json.loads(body)
            items = data.get("data", data if isinstance(data, list) else [])
            return [{"id": m.get("id", ""), "display_name": m.get("display_name", "")}
                    for m in items if isinstance(m, dict)]
        finally:
            conn.close()


# --------------------------------------------------------------------------
# endpoint resolution (direct vs tunnel vs auto)
# --------------------------------------------------------------------------
def resolve_endpoint(cfg: dict, *, force: bool = False, log=print) -> tuple[str, dict]:
    """Return (base_url, diagnostics).

    In `auto` mode the direct base_url is probed first; if it is not a Messages
    API (HTML SPA, 405, DNS failure), the SSH tunnel is brought up and the probe
    is repeated against 127.0.0.1:<local_port>.
    """
    mode = cfg["transport"]["mode"]
    base = cfg["gateway"]["base_url"]
    tunnel = Tunnel(cfg, log=log)
    diag: dict[str, Any] = {"mode": mode, "attempts": []}

    if mode in ("direct", "auto"):
        p = probe(base, cfg) if not force else {**probe(base, cfg)}
        diag["attempts"].append({"target": base, **p})
        if p["ok"] or mode == "direct":
            diag["transport"] = "direct"
            if not p["ok"]:
                diag["warning"] = (
                    f"direct probe failed ({p['reason']}): {p.get('detail', '')}. "
                    "Requests will likely fail; consider transport.mode = 'tunnel'."
                )
            return base, diag

    if mode in ("tunnel", "auto"):
        if cfg["transport"]["tunnel"].get("auto_start", True):
            tunnel.start()
        else:
            st = tunnel.running()
            if not st:
                raise EndpointError(
                    "transport.mode=tunnel but no tunnel is running and "
                    "auto_start=false; run `cg tunnel start`"
                )
        local = (f"http://{cfg['transport.tunnel'].get('bind_host', '127.0.0.1')}:"
                 f"{cfg['transport.tunnel'].get('local_port', 8787)}")
        p2 = probe(local, cfg)
        diag["attempts"].append({"target": local, **p2})
        diag["transport"] = "tunnel"
        if not p2["ok"]:
            raise EndpointError(
                "tunnel is up but the forwarded endpoint is still not a Messages API "
                f"({p2['reason']}: {p2.get('detail', '')}).\n"
                f"direct probe: {diag['attempts'][0]['reason']}\n"
                "Verify gateway.base_url and transport.tunnel.remote_host."
            )
        return local, diag

    raise EndpointError(f"unsupported transport.mode {mode!r}")
