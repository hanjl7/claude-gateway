#!/usr/bin/env python3
"""cg -- talk to Claude through a gateway, with automatic model/effort routing
and context compaction.

Designed for people who never want to see an API call: every command prints one
human sentence plus the answer. `--json` switches to machine output for callers
such as WorkBuddy itself.

Examples
--------
    cg setup --base-url https://cc-api.example.com          # one-time
    cg doctor                                              # plain-language health check
    cg ask "把这季度销售数据整理成三条结论"
    cg ask "review 这个架构方案" --strategy per_turn
    cg chat
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _init_console() -> None:
    """Windows consoles default to GBK; Chinese output would crash or garble."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _ensure_python() -> None:
    """tomllib needs 3.11+. Login shells sometimes resolve an older python3,
    so hop to a newer interpreter (prefer WorkBuddy's bundled one)."""
    if sys.version_info >= (3, 11):
        return
    import glob
    import shutil
    import subprocess

    home = Path.home()
    base = home / ".workbuddy" / "binaries" / "python"
    patterns = ["versions/*/bin/python3", "versions/*/python.exe",
                "versions/*/Scripts/python.exe", "current/bin/python3",
                "current/python.exe"]
    cands: list[str] = []
    for pat in patterns:
        cands += sorted(glob.glob(str(base / pat)), reverse=True)
    cands += ["python3.13", "python3.12", "python3.11", "py", "python"]
    for cand in cands:
        exe = cand if os.path.sep in cand else shutil.which(cand)
        if not exe or not os.path.isfile(exe) or os.path.realpath(exe) == os.path.realpath(sys.executable):
            continue
        args = [exe, "-c",
                "import sys;print(sys.version_info[0]*100+sys.version_info[1])"]
        if Path(exe).name.lower() in ("py", "py.exe"):
            args.insert(1, "-3")
        try:
            ver = subprocess.run(args, capture_output=True, text=True,
                                 timeout=10).stdout.strip()
        except Exception:
            continue
        if ver.isdigit() and int(ver) >= 311:
            os.execv(exe, [exe, os.path.abspath(__file__), *sys.argv[1:]])
    sys.stderr.write(
        f"需要 Python 3.11+，当前是 {sys.version.split()[0]}。\n"
        "WorkBuddy 自带 3.13，可直接用它的解释器：\n"
        "  ~/.workbuddy/binaries/python/versions/*/bin/python3 scripts/cg.py ...\n")
    sys.exit(2)



_init_console()
_ensure_python()

import cfg as cfgmod
import context as ctxmod
import llm
import resolver
import router
import sessions as sessmod
import transport

C_OK, C_WARN, C_BAD, C_DIM, C_OFF = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"


def _color(cfg: dict | None = None) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    mode = (cfg or {}).get("ui", {}).get("color", "auto")
    return sys.stdout.isatty() if mode == "auto" else mode == "always"


def say(msg: str, *, dim: bool = False, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    if dim and sys.stderr.isatty():
        msg = f"{C_DIM}{msg}{C_OFF}"
    print(msg, file=stream)


# --------------------------------------------------------------------------
# shared setup
# --------------------------------------------------------------------------
def _boot(args, need_endpoint: bool = True):
    cfg = cfgmod.load_config(getattr(args, "config", None))
    key = cfgmod.api_key(cfg, required=need_endpoint)
    base, diag = (None, {})
    backend = None
    if need_endpoint:
        base, diag = transport.resolve_endpoint(cfg, log=lambda m: say(m, dim=True, err=True))
        backend = llm.make_backend(cfg, base, key,
                                   log=lambda m: say(m, dim=True, err=True))
        # logical name -> newest real model; cached, never fatal
        resolver.refresh(cfg, backend, log=lambda m: say(m, dim=True, err=True))
    return cfg, key, base, diag, backend


def _store(cfg) -> sessmod.Store:
    return sessmod.Store(cfgmod.state_home())


def _md(a: float, b: float, usage: dict, cfg: dict) -> float:
    return (usage.get("input_tokens", 0) * a +
            usage.get("output_tokens", 0) * b +
            usage.get("cache_read_input_tokens", 0) * a * 0.1 +
            usage.get("cache_creation_input_tokens", 0) * a * 1.25) / 1_000_000


def estimate_cost(cfg: dict, alias: str, usage: dict) -> float:
    spec = cfgmod.model_spec(cfg, alias)
    return _md(float(spec.get("input_cost", 3.0)), float(spec.get("output_cost", 15.0)),
               usage, cfg)


# --------------------------------------------------------------------------
# setup / doctor
# --------------------------------------------------------------------------
def cmd_setup(args) -> int:
    home = cfgmod.state_home()
    cfg_path = home / "config.toml"
    cfg = cfgmod.load_config(args.config)
    base = args.base_url or cfg["gateway"]["base_url"]
    mode = args.transport or cfg["transport"]["mode"]
    strategy = args.strategy or cfg["routing"]["strategy"]

    lines = [
        "# generated by `cg setup` -- safe to edit",
        "[gateway]",
        f'base_url = "{base}"',
        "",
        "[transport]",
        f'mode = "{mode}"',
        "",
        "[routing]",
        f'strategy = "{strategy}"',
        "",
    ]
    if not cfg_path.exists() or args.force:
        cfg_path.write_text("\n".join(lines), encoding="utf-8")
        say(f"已写入配置：{cfg_path}")
    else:
        say(f"配置已存在，保持不动：{cfg_path}（用 --force 覆盖）")

    key_file = Path(cfg["gateway"]["api_key_file"]).expanduser()
    if args.key_stdin:
        key = sys.stdin.read().strip()
        if key:
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key_file.write_text(key, encoding="utf-8")
            key_file.chmod(0o600)
            say(f"已保存 API Key 到 {key_file}（权限 600）")
    elif not cfgmod.api_key(cfgmod.load_config(args.config), required=False):
        say("提示：还没有 API Key。二选一：", err=True)
        say(f"  · 写入文件：echo '你的key' > {key_file} && chmod 600 {key_file}", err=True)
        say("  · 或设环境变量 CLAUDE_GATEWAY_API_KEY", err=True)

    say("")
    return cmd_doctor(args)


def cmd_doctor(args) -> int:
    cfg = cfgmod.load_config(getattr(args, "config", None))
    ok_all = True
    say("Claude 网关体检")
    say("─" * 44)

    say(f"配置文件    {', '.join(cfg['_meta']['files']) or '(仅内置默认值)'}")
    say(f"数据目录    {cfg['_meta']['state_home']}")

    key = cfgmod.api_key(cfg, required=False)
    names = cfgmod.env_key_names(cfg)
    if key:
        label = "自建 Key" if key.startswith("cgw_") else "API Key"
        src = next((n for n in names if os.environ.get(n)), "环境变量")
        say(f"{label:<11} {C_OK}已绑定{C_OFF} {cfgmod.mask(key)}  ${src}")
    else:
        ok_all = False
        say(f"绑定状态    {C_BAD}未绑定{C_OFF} —— 没有 Key 一律拒绝使用")
        say("            首次使用执行一次：cg bind cgw_live_xxx")
        say("            绑定后重开终端或重启 WorkBuddy")

    base = cfg["gateway"]["base_url"]
    label = "网关直连"
    if cfg["transport"]["mode"] in ("tunnel", "auto"):
        label = "网关连通"
        try:
            eff, diag = transport.resolve_endpoint(
                cfg, log=lambda m: say(m, dim=True))
            p = diag["attempts"][-1]
            base = eff
        except Exception as exc:  # noqa: BLE001
            p = {"ok": False, "reason": "tunnel", "detail": str(exc)}
    else:
        p = transport.probe(base, cfg)
    if p["ok"]:
        say(f"{label}    {C_OK}可用{C_OFF} {base} ({p['reason']})")
    else:
        ok_all = False
        say(f"{label}    {C_BAD}不可用{C_OFF} {base}")
        say(f"            原因：{p['reason']} — {p.get('detail','')}")
        if p["reason"].startswith("html_"):
            say("            网关返回了 HTML 错误页。多半是访问令牌失效，或地址不对。")
            say("            换一把：cg bind cgw_live_xxx；或联系管理员。")
        elif p["reason"] == "web_spa":
            say("            这是网页应用而不是 API。请向管理员确认正确的 API 域名/路径，")
            say("            或在配置里把 gateway.base_url 改成真正的网关地址。")
        elif p["reason"] in ("dns", "connect"):
            say("            网络不通。可尝试 transport.mode = \"tunnel\" 走内网跳板机。")

    tcfg = cfg["transport"]
    if tcfg["mode"] in ("tunnel", "auto"):
        st = transport.Tunnel(cfg, log=lambda m: say(m, dim=True)).status()
        flag = C_OK + "运行中" + C_OFF if st["alive"] else C_DIM + "未启动" + C_OFF
        say(f"跳板隧道    {flag}  {st['forward']}  -> {st['configured_target']}")

    try:
        kind = cfg["backend"]["kind"]
        if kind == "cli" and not llm.CliBackend.available(cfg):
            ok_all = False
            say(f"运行后端    {C_BAD}claude 命令未安装{C_OFF} -> 改回 backend.kind = \"http\"")
        elif kind == "auto":
            real = "cli" if llm.CliBackend.available(cfg) else "http"
            say(f"运行后端    {C_OK}auto -> {real}{C_OFF}")
        else:
            say(f"运行后端    {C_OK}{kind}{C_OFF}")
    except Exception as exc:  # noqa: BLE001
        say(f"运行后端    {C_BAD}{exc}{C_OFF}")

    if key and p.get("ok"):
        try:
            resolver.refresh(cfg, llm.make_backend(cfg, base, key, log=lambda m: None),
                             log=lambda m: say(m, dim=True))
        except Exception:  # noqa: BLE001  keep the report going
            pass

    g = cfg["gateway"]
    if g.get("tls_ca_file"):
        say(f"传输安全    {C_OK}固定证书{C_OFF} {Path(g['tls_ca_file']).name}"
            f"（{g.get('auth_header')} 鉴权）")
        if key and not key.startswith("cgw_"):
            say(f"            {C_WARN}当前不是公司自建 Key（cgw_live_*），可能是上游 Key{C_OFF}")
    elif str(g.get("base_url", "")).startswith("http://"):
        say(f"传输安全    {C_WARN}明文 HTTP{C_OFF}（仅本机回环可接受）")
    say(f"默认模型    {cfg['models']['default']}  "
        f"(当前策略 {cfg['routing']['strategy']})")
    policy = cfg["models"].get("resolve", "pinned")
    pairs = [f"{a}->{cfgmod.model_ref(cfg, a)}" for a in cfg["models"]["registry"]]
    if policy == "latest":
        src = "网关最新" if any(cfgmod.resolved(a) for a in cfg["models"]["registry"]) else "内置兜底"
    else:
        src = "固定版本"
    say(f"模型解析    {C_OK}{src}{C_OFF} " + "  ".join(pairs))

    if key and p["ok"]:
        try:
            client = transport.Client(cfg, base, key)
            models = client.list_models()
            ids = [m["id"] for m in models][:8]
            say(f"模型列表    {C_OK}{len(models)} 个{C_OFF} {', '.join(ids)}")
            want = cfgmod.model_ref(cfg, cfg["models"]["default"])
            if want and not any(want in i for i in ids):
                ok_all = False
                say(f"            {C_WARN}默认模型 {want} 不在列表里，运行时将走降级链{C_OFF} "
                    f"{' -> '.join(cfg['models']['fallback_chain'])}")
        except Exception as exc:  # noqa: BLE001
            ok_all = False
            say(f"模型列表    {C_BAD}取不到{C_OFF} {type(exc).__name__}: {exc}")

    say("─" * 44)
    say(f"{C_OK}可以正常使用{C_OFF}" if ok_all else f"{C_WARN}还有问题需要处理，见上{C_OFF}")
    return 0 if ok_all else 1


# --------------------------------------------------------------------------
# routing helpers
# --------------------------------------------------------------------------
def route_for(
    cfg: dict,
    session: sessmod.Session,
    text: str,
    *,
    strategy: str,
    force_model: str | None,
    force_think: str | None,
    has_attachment: bool = False,
) -> tuple[router.Decision, router.SwitchDecision]:
    if strategy == "fixed":
        alias = force_model or cfg["models"]["default"]
        thinking = force_think or "medium"
        d = router.Decision(model=alias, tier=cfgmod.tier_of(cfg, alias), thinking=thinking,
                            confidence=1.0, scores={}, source="fixed",
                            reasons=["fixed 策略：不自动切换"])
        return d, router.SwitchDecision(False, "fixed 策略")

    d = router.decide(
        cfg, text,
        current_model=session.model or None,
        history_chars=len(session.state_card or "") + sum(len(t.text) for t in session.turns),
        has_attachment=has_attachment,
        force_model=force_model,
        force_thinking=force_think,
    )
    if strategy == "per_subconversation":
        # 主对话允许降级/升级，但门槛比 per_turn 更高：只在档位明显变化时才换，
        # 独立任务仍建议走子对话，避免污染主线上下文。
        mult = float(cfg["routing"].get("subconv_inertia_multiplier", 1.5))
        if d.model != (session.model or "") and d.confidence < float(
            cfg["routing"].get("inertia", 0.15)
        ) * mult:
            d.reasons.append(
                f"置信差 {d.confidence:.2f} 未达子对话策略门槛 "
                f"({float(cfg['routing'].get('inertia', 0.15)) * mult:.2f})，沿用当前模型"
            )
            if session.model:
                d.model = session.model
                d.tier = cfgmod.tier_of(cfg, session.model)

    sw = router.should_switch(
        cfg, d,
        current_model=session.model or None,
        turns_since_switch=session.turns_since_switch,
        switches_used=session.switches,
        context_tokens=session.context_tokens,
    )
    if strategy == "per_subconversation" and session.kind == "root":
        sw = router.SwitchDecision(
            sw.switch, f"per_subconversation：{sw.reason}")
    return d, sw


def _history(cfg: dict, s: sessmod.Session) -> list[dict]:
    keep = int(cfg["context"].get("keep_recent_turns", 6))
    return s.render_context(keep_recent=keep)


# --------------------------------------------------------------------------
# ask
# --------------------------------------------------------------------------
def cmd_ask(args) -> int:
    cfg, key, base, diag, backend = _boot(args)
    store = _store(cfg)
    session = store.load(args.session)
    if args.new or session is None:
        session = store.create(
            strategy=args.strategy or cfg["routing"]["strategy"],
            model=cfg["models"]["default"],
            title=args.title or args.text[:40],
        )
        store.set_active(session.id)
        if args.session and args.session != session.id:
            say(f"未找到会话 {args.session}，已新建 {session.id}", err=True)
    strategy = args.strategy or session.strategy or cfg["routing"]["strategy"]
    session.strategy = strategy

    # 0. attach child task? child conversations get their own session + model
    if args.child:
        parent = session
        parent.state_card = parent.state_card or ctxmod._extractive_card(
            parent, "", int(cfg["context"].get("state_card_max_tokens", 900)))
        child = store.create(kind="child", parent=parent.id, strategy=strategy,
                             model=cfg["models"]["default"], title=args.child[:40])
        parent.children.append(child.id)
        store.save(parent)
        say(f"已开启子对话 {child.id}（父 {parent.id}，模型由路由决定）", dim=True)
        session = child

    # 1. compact before spending anything on a big context
    do_compact, ratio, why = ctxmod.should_compact(cfg, session)
    if do_compact:
        say(f"上下文 {ratio:.0%} 偏高，先压缩… ({why})", dim=True)
        card = ctxmod.compact_session(cfg, session, backend=backend, reason=why)
        store.artifact(session.id, f"state_card_{int(time.time())}.md", card)

    # 2. route + decide whether a switch is worth it
    decision, switch = route_for(
        cfg, session, args.text, strategy=strategy,
        force_model=args.model, force_think=args.think,
        has_attachment=bool(args.file),
    )
    if switch.switch:
        if session.context_tokens > int(cfg["routing"]["compact_before_switch_over_tokens"]):
            say("切换前先压缩上下文，避免整段重读…", dim=True)
            ctxmod.compact_session(cfg, session, backend=backend,
                                   reason="model switch")
        session.switches += 1
        session.turns_since_switch = 0
    else:
        session.turns_since_switch += 1
    session.model = decision.model
    session.thinking = decision.thinking

    prompt = args.text
    if args.file:
        body = Path(args.file).expanduser().read_text(encoding="utf-8", errors="replace")
        prompt = f"<file path=\"{args.file}\">\n{body}\n</file>\n\n{prompt}"

    system = cfg["backend"].get("append_system_prompt", "") or ""
    if session.state_card and backend.name == "http":
        system = (system + "\n\n以下是本对话此前的状态卡，请据此继续，不要复述：\n\n"
                  + session.state_card).strip()

    session.turns.append(sessmod.Turn(role="user", text=args.text, meta={"file": args.file or ""}))
    say(f"[{decision.model} · thinking={decision.thinking} · "
        f"{strategy} · ctx≈{session.context_tokens:,}t]", dim=True, err=True)
    if args.show_routing:
        say(decision.explain(), dim=True, err=True)

    def on_text(chunk: str) -> None:
        if not args.json and not args.json_out:
            sys.stdout.write(chunk)
            sys.stdout.flush()

    result = None
    tried: list[str] = []
    chain = [decision.model] + [m for m in cfg["models"]["fallback_chain"]
                                if m != decision.model]
    for i, alias in enumerate(chain):
        tried.append(alias)
        try:
            result = backend.complete(
                model=alias, system=system, prompt=prompt,
                max_tokens=args.max_tokens, thinking=decision.thinking,
                resume=session.cli_session_id or None,
                history=_history(cfg, session) if backend.name == "http" else None,
                allow_tools=not args.no_tools,
                on_text=None if (args.json or args.json_out) else on_text,
            )
            if alias != decision.model:
                say(f"（{decision.model} 不可用，已降级到 {alias}）", dim=True, err=True)
                session.notes.append(f"fallback {decision.model}->{alias}")
            break
        except transport.ModelUnavailable as exc:
            say(f"{alias} 不可用：{exc}", dim=True, err=True)
            if i == len(chain) - 1:
                raise
        except llm.BackendError as exc:
            # stale CLI session: drop it and retry once without --resume
            if session.cli_session_id and "session" in str(exc).lower():
                session.cli_session_id = ""
                result = backend.complete(
                    model=alias, system=system, prompt=prompt,
                    max_tokens=args.max_tokens, thinking=decision.thinking,
                    history=_history(cfg, session),
                    on_text=None if (args.json or args.json_out) else on_text,
                )
                break
            raise

    assert result is not None
    if args.json or args.json_out:
        pass
    else:
        if not result.text.endswith("\n"):
            print()

    session.turns.append(sessmod.Turn(
        role="assistant", text=result.text, model=result.model or decision.model,
        thinking=decision.thinking, usage=result.usage,
        meta={"cost_usd": result.cost_usd, "latency_s": round(result.latency_s, 2),
              "backend": result.backend},
    ))
    session.add_usage(result.usage)
    if result.session_id:
        session.cli_session_id = result.session_id
    if session.kind == "child" and session.parent:
        parent = store.load(session.parent)
        if parent:
            parent.turns.append(ctxmod.child_result_turn(session, result.text))
            store.save(parent)
    store.save(session)

    cost = estimate_cost(cfg, decision.model, result.usage) or result.cost_usd
    say(f"[{result.usage.get('input_tokens',0)}+{result.usage.get('output_tokens',0)}t"
        f" · ≈${cost:.3f} · {result.latency_s:.1f}s"
        f"{' · tried ' + ','.join(tried) if len(tried) > 1 else ''}]",
        dim=True, err=True)

    if args.json_out:
        print(json.dumps({
            "answer": result.text,
            "session": session.id,
            "routing": decision.as_dict(),
            "switch": switch.as_dict(),
            "usage": result.usage,
            "cost_usd": round(cost, 4),
            "latency_s": round(result.latency_s, 2),
            "transport": diag.get("transport"),
            "backend": result.backend,
        }, ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------
# chat REPL
# --------------------------------------------------------------------------
def cmd_chat(args) -> int:
    cfg, *_ = _boot(args, need_endpoint=False)
    say("交互模式：/model <名> · /think <级> · /strategy <模式> · /compact · /new · /child <任务> · /quit")
    overrides: dict = {}
    while True:
        try:
            line = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            say("\n再见")
            return 0
        if not line:
            continue
        if line.startswith("/"):
            cmd, _, rest = line[1:].partition(" ")
            rest = rest.strip()
            if cmd in ("quit", "exit", "q"):
                return 0
            if cmd == "model":
                overrides["model"] = rest or None
                say(f"模型覆盖 -> {overrides['model'] or '自动'}")
                continue
            if cmd == "think":
                overrides["think"] = rest or None
                say(f"思考等级 -> {overrides['think'] or '自动'}")
                continue
            if cmd == "strategy":
                overrides["strategy"] = rest or None
                say(f"策略 -> {overrides['strategy'] or '自动'}")
                continue
            if cmd == "new":
                overrides["new"] = True
                say("下一轮开启新会话")
                continue
            if cmd == "compact":
                store = _store(cfg)
                s = store.load()
                if s:
                    card = ctxmod.compact_session(cfg, s, reason="manual")
                    store.save(s)
                    say(f"已压缩，状态卡 {len(card)} 字符")
                continue
            if cmd == "child":
                overrides["child"] = rest
                continue
            say(f"未知命令 /{cmd}")
            continue

        ns = argparse.Namespace(**vars(args))
        ns.text = line
        ns.child = overrides.pop("child", None)
        ns.model = overrides.get("model", args.model)
        ns.think = overrides.get("think", args.think)
        ns.strategy = overrides.get("strategy", args.strategy)
        ns.new = overrides.pop("new", False)
        ns.json_out = False
        try:
            cmd_ask(ns)
        except Exception as exc:  # noqa: BLE001
            say(f"出错：{type(exc).__name__}: {exc}", err=True)


# --------------------------------------------------------------------------
# other commands
# --------------------------------------------------------------------------
def cmd_route(args) -> int:
    cfg = cfgmod.load_config(args.config)
    try:
        key = cfgmod.api_key(cfg, required=False)
        if key:
            base, _ = transport.resolve_endpoint(cfg, log=lambda m: None)
            resolver.refresh(cfg, llm.make_backend(cfg, base, key, log=lambda m: None),
                             log=lambda m: None)
    except Exception:  # noqa: BLE001  route must work offline
        pass
    store = _store(cfg)
    session = store.load(args.session) or sessmod.Session(
        id="preview", model=cfg["models"]["default"])
    d, sw = route_for(cfg, session, args.text,
                      strategy=args.strategy or cfg["routing"]["strategy"],
                      force_model=args.model, force_think=args.think)
    if args.json:
        print(json.dumps({"decision": d.as_dict(), "switch": sw.as_dict()},
                         ensure_ascii=False, indent=2))
    else:
        say(d.explain())
        say(f"switch  : {sw.switch} — {sw.reason}")
        if sw.cost_note:
            say(f"cost    : {sw.cost_note}")
    return 0


def cmd_models(args) -> int:
    cfg, key, base, diag, backend = _boot(args)
    try:
        models = backend.list_models()
    except Exception as exc:  # noqa: BLE001
        say(f"取模型列表失败：{type(exc).__name__}: {exc}", err=True)
        models = []
    if args.json:
        print(json.dumps({"gateway": models,
                          "registry": cfg["models"]["registry"]},
                         ensure_ascii=False, indent=2))
        return 0
    say(f"网关 {base} 返回 {len(models)} 个模型：")
    for m in models:
        say(f"  · {m['id']}")
    try:
        resolver.refresh(cfg, backend, force=args.refresh, log=lambda m: say(m, dim=True))
    except Exception:  # noqa: BLE001
        pass
    say("\n别名解析（每行取网关最新）：")
    for alias, spec in cfg["models"]["registry"].items():
        mark = " *" if alias == cfg["models"]["default"] else "  "
        resolved_id = cfgmod.model_ref(cfg, alias)
        note = "在线" if cfgmod.resolved(alias) else "内置"
        say(f" {mark} {alias:<8} -> {resolved_id:<24} {spec.get('tier',''):<9} {note}")
    return 0


def cmd_session(args) -> int:
    cfg = cfgmod.load_config(args.config)
    store = _store(cfg)
    if args.action == "list":
        rows = store.list(args.limit)
        if args.json:
            print(json.dumps([sessmod.summarize_session(s) for s in rows],
                             ensure_ascii=False, indent=2))
            return 0
        if not rows:
            say("还没有会话")
            return 0
        active = store.active_id()
        for s in rows:
            flag = "*" if s.id == active else " "
            say(f"{flag} {s.id}  {s.model or '-':<8} {len(s.turns):>3}轮 "
                f"{s.context_tokens:>7,}t  {(s.title or '')[:40]}")
        return 0

    if args.action == "show":
        s = store.load(args.id)
        if not s:
            say("没有找到该会话", err=True)
            return 1
        data = sessmod.summarize_session(s)
        data["state_card"] = s.state_card
        data["transport"] = s.transport
        data["notes"] = s.notes
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        for k, v in data.items():
            say(f"{k:<14}{v}")
        return 0

    if args.action == "use":
        s = store.load(args.id)
        if not s:
            say("没有找到该会话", err=True)
            return 1
        store.set_active(s.id)
        say(f"已切换到 {s.id}")
        return 0

    if args.action == "new":
        s = store.create(strategy=cfg["routing"]["strategy"],
                         model=cfg["models"]["default"], title=args.title or "")
        store.set_active(s.id)
        say(f"已新建 {s.id}")
        return 0

    if args.action == "tree":
        rows = store.list(200)
        by_parent: dict[str | None, list] = {}
        for s in rows:
            by_parent.setdefault(s.parent, []).append(s)
        say(f"root 会话 {len(by_parent.get(None, []))} 个")

        def walk(pid: str | None, depth: int) -> None:
            for s in by_parent.get(pid, []):
                say("  " * depth + f"└ {s.id} {s.model} ({len(s.turns)}轮)")
                walk(s.id, depth + 1)

        walk(None, 0)
        return 0

    if args.action == "export":
        s = store.load(args.id)
        if not s:
            say("没有找到该会话", err=True)
            return 1
        out = Path(args.out or f"{s.id}.md")
        lines = [f"# {s.title or s.id}", "", f"- 模型: {s.model}",
                 f"- 传输: {s.transport}", ""]
        if s.state_card:
            lines += ["## 状态卡", "", s.state_card, ""]
        for t in s.turns:
            lines += [f"### {t.role} ({t.model or '-'}, {time.strftime('%H:%M', time.localtime(t.ts))})",
                      "", t.text, ""]
        out.write_text("\n".join(lines), encoding="utf-8")
        say(f"已导出 {out}")
        return 0
    return 1


def cmd_compact(args) -> int:
    cfg, key, base, diag, backend = _boot(args)
    store = _store(cfg)
    s = store.load(args.session)
    if not s:
        say("没有可压缩的会话", err=True)
        return 1
    card = ctxmod.compact_session(cfg, s, backend=backend, reason="manual")
    store.artifact(s.id, f"state_card_{int(time.time())}.md", card)
    store.save(s)
    if args.json:
        print(json.dumps({"session": s.id, "state_card": card,
                          "context_tokens": s.context_tokens}, ensure_ascii=False, indent=2))
    else:
        say(card)
        say(f"\n已压缩：{s.id}，当前上下文 ≈{s.context_tokens:,} tokens", err=True)
    return 0


def cmd_tunnel(args) -> int:
    cfg = cfgmod.load_config(args.config)
    t = transport.Tunnel(cfg, log=print)
    if args.action == "start":
        t.start(force=args.force)
        return 0
    if args.action == "stop":
        t.stop()
        return 0
    print(json.dumps(t.status(), ensure_ascii=False, indent=2))
    return 0


RC_BEGIN = "# >>> claude-gateway key >>>"
RC_END = "# <<< claude-gateway key <<<"


def _rc_target() -> Path:
    home = Path.home()
    shell = os.environ.get("SHELL", "")
    if shell.endswith("zsh"):
        return home / ".zshenv"          # zsh reads this for *every* invocation
    if shell.endswith("bash"):
        return home / ".bashrc"
    return home / ".profile"


def _upsert_block(path: Path, key: str) -> None:
    block = f"{RC_BEGIN}\nexport CLAUDE_GATEWAY_KEY='{key}'\n{RC_END}\n"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if RC_BEGIN in text and RC_END in text:
        head, _, rest = text.partition(RC_BEGIN)
        _, _, tail = rest.partition(RC_END)
        text = head + block + tail.lstrip("\n")
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    path.write_text(text, encoding="utf-8")


def _remove_block(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    if RC_BEGIN not in text:
        return False
    head, _, rest = text.partition(RC_BEGIN)
    _, _, tail = rest.partition(RC_END)
    path.write_text((head.rstrip("\n") + "\n" + tail.lstrip("\n")).rstrip("\n") + "\n",
                    encoding="utf-8")
    return True


def _read_block(path: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    if RC_BEGIN not in text:
        return None
    seg = text.split(RC_BEGIN, 1)[1].split(RC_END, 1)[0]
    for line in seg.splitlines():
        line = line.strip()
        if line.startswith("export "):
            val = line.split("=", 1)[1].strip().strip("'\"")
            return val or None
    return None


def cmd_bind(args) -> int:
    """首次使用：校验 Key 后写入环境变量，之后每次调用都校验这个变量。"""
    cfg = cfgmod.load_config(getattr(args, "config", None))
    key = args.key.strip()

    if len(key) < 16:
        say("Key 太短（至少 16 个字符）。向管理员要一个 cgw_live_... 开头的。", err=True)
        return 2

    say("→ 校验 Key 是否可用…")
    base = cfg["gateway"]["base_url"]
    try:
        probe_result = transport.probe(base, {**cfg, "gateway": {**cfg["gateway"],
                                                               "_skip_cache": True}})
        client = transport.Client(cfg, base, key)
        models = client.list_models()
        say(f"  {C_OK}可用{C_OFF} {len(models)} 个模型")
    except transport.AuthError:
        say(f"  {C_BAD}被网关拒绝{C_OFF}：Key 无效或已吊销", err=True)
        return 4
    except Exception as exc:  # noqa: BLE001
        say(f"  {C_BAD}校验失败{C_OFF}：{type(exc).__name__}: {exc}", err=True)
        say("  网络问题可以先绑定，稍后再用 doctor 复查；Key 无效则必须换。", err=True)

    if os.name == "nt":
        if not _bind_windows_user_env(key):
            say(f"  {C_BAD}写入用户环境变量失败{C_OFF}：可以只在本窗口临时生效", err=True)
            say("  改用 PowerShell 手动设置：", err=True)
            say(f'    [Environment]::SetEnvironmentVariable("CLAUDE_GATEWAY_KEY","{key}","User")',
                err=True)
        else:
            say("→ 已写入用户环境变量（当前用户，永久生效）")
    else:
        rc = _rc_target()
        _upsert_block(rc, key)
        say(f"→ 已写入环境变量配置：{rc}")
    os.environ["CLAUDE_GATEWAY_KEY"] = key

    say("")
    say(f"{C_OK}绑定完成{C_OFF}。Key 只存在环境变量里（{cfgmod.mask(key)}），skill 包里不再携带。")
    if os.name == "nt":
        say(f'{C_DIM}当前 PowerShell 窗口立即生效： '
            f'$env:CLAUDE_GATEWAY_KEY = "{key}"{C_OFF}')
        say(f"{C_DIM}重开终端或重启 WorkBuddy 后自动生效。{C_OFF}")
    else:
        say(f'{C_DIM}当前终端立即生效： eval "$(python3 scripts/cg.py env --sh)"{C_OFF}')
        say(f"{C_DIM}新开终端或重启 WorkBuddy 后自动生效。{C_OFF}")
    return 0


def _bind_windows_user_env(key: str) -> bool:
    r"""Persist into HKCU\Environment. setx first, PowerShell as the fallback."""
    import subprocess

    for cmd in (
        ["setx", "CLAUDE_GATEWAY_KEY", key],
        ["powershell", "-NoProfile", "-Command",
         f'[Environment]::SetEnvironmentVariable("CLAUDE_GATEWAY_KEY","{key}","User")'],
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def cmd_unbind(args) -> int:
    removed = False
    if os.name != "nt":
        for name in (".zshenv", ".bashrc", ".profile", ".zprofile", ".bash_profile"):
            removed = _remove_block(Path.home() / name) or removed
    else:
        import subprocess
        for cmd in (
            ["reg", "delete", "HKCU\\Environment", "/v", "CLAUDE_GATEWAY_KEY", "/f"],
            ["powershell", "-NoProfile", "-Command",
             '[Environment]::SetEnvironmentVariable("CLAUDE_GATEWAY_KEY",$null,"User")'],
        ):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                if r.returncode == 0:
                    removed = True
                    break
            except Exception:  # noqa: BLE001
                continue
    os.environ.pop("CLAUDE_GATEWAY_KEY", None)
    say("已解除绑定，之后所有调用都会被拒绝。" if removed else "本来就没有绑定。")
    return 0


def cmd_env(args) -> int:
    """打印 export 语句，供当前 shell 立即加载（不是绕过校验，只是加载变量）。"""
    cfg = cfgmod.load_config(getattr(args, "config", None))
    key = cfgmod.api_key(cfg, required=False)
    if not key:
        for name in (".zshenv", ".bashrc", ".profile"):
            key = _read_block(Path.home() / name)
            if key:
                break
    if not key:
        say("没有可用的 Key，先执行 cg bind cgw_live_xxx", err=True)
        return 5
    if getattr(args, "ps", False):
        print(f'$env:CLAUDE_GATEWAY_KEY = "{key}"')
    elif args.sh:
        print(f"export CLAUDE_GATEWAY_KEY='{key}'")
    else:
        print(cfgmod.mask(key))
    return 0


def cmd_config(args) -> int:
    cfg = cfgmod.load_config(args.config)
    if args.action == "path":
        for f in cfg["_meta"]["files"] or ["(built-in defaults only)"]:
            print(f)
        print(cfgmod.state_home() / "config.toml")
        return 0
    print(cfgmod.show(cfg))
    return 0


# --------------------------------------------------------------------------
# argument parsing
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cg", description="Claude 网关客户端")
    p.add_argument("--config", help="指定配置文件")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("setup", help="初始化配置与密钥")
    sp.add_argument("--base-url")
    sp.add_argument("--transport", choices=["direct", "tunnel", "auto"])
    sp.add_argument("--strategy", choices=["per_turn", "per_subconversation", "fixed"])
    sp.add_argument("--key-stdin", action="store_true", help="从 stdin 读取 API Key")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_setup)

    sp = sub.add_parser("doctor", help="体检：网络/密钥/模型")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("ask", help="提问")
    sp.add_argument("text")
    sp.add_argument("--session")
    sp.add_argument("--new", action="store_true")
    sp.add_argument("--title")
    sp.add_argument("--child", help="以子对话方式执行该任务")
    sp.add_argument("--strategy", choices=["per_turn", "per_subconversation", "fixed"])
    sp.add_argument("--model")
    sp.add_argument("--think", choices=["none", "low", "medium", "high", "xhigh", "max"])
    sp.add_argument("--max-tokens", type=int)
    sp.add_argument("--file", help="附加一个文本文件到本次提问")
    sp.add_argument("--no-tools", action="store_true")
    sp.add_argument("--show-routing", action="store_true")
    sp.add_argument("--json", action="store_true", help="只输出答案正文")
    sp.add_argument("--json-out", action="store_true", help="输出完整结构化结果")
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("route", help="查看某句话的模型判定（不调用）")
    sp.add_argument("text")
    sp.add_argument("--session")
    sp.add_argument("--strategy", choices=["per_turn", "per_subconversation", "fixed"])
    sp.add_argument("--model")
    sp.add_argument("--think")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_route)

    sp = sub.add_parser("chat", help="交互模式")
    sp.add_argument("--session")
    sp.add_argument("--strategy", choices=["per_turn", "per_subconversation", "fixed"])
    sp.add_argument("--model")
    sp.add_argument("--think")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--json-out", action="store_true")
    sp.add_argument("--child")
    sp.add_argument("--new", action="store_true")
    sp.add_argument("--title")
    sp.add_argument("--file")
    sp.add_argument("--max-tokens", type=int)
    sp.add_argument("--no-tools", action="store_true")
    sp.add_argument("--show-routing", action="store_true")
    sp.set_defaults(func=cmd_chat)

    sp = sub.add_parser("models", help="列出网关模型与别名解析")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--refresh", action="store_true", help="忽略缓存重新解析")
    sp.set_defaults(func=cmd_models)

    sp = sub.add_parser("session", help="会话管理")
    sp.add_argument("action", choices=["list", "show", "use", "new", "tree", "export"])
    sp.add_argument("id", nargs="?")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--title")
    sp.add_argument("--out")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_session)

    sp = sub.add_parser("compact", help="压缩当前会话上下文")
    sp.add_argument("--session")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_compact)

    sp = sub.add_parser("tunnel", help="SSH 隧道")
    sp.add_argument("action", choices=["start", "stop", "status"])
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_tunnel)

    sp = sub.add_parser("bind", help="首次使用：校验并写入环境变量")
    sp.add_argument("key")
    sp.set_defaults(func=cmd_bind)

    sp = sub.add_parser("unbind", help="解除绑定并清除环境变量")
    sp.set_defaults(func=cmd_unbind)

    sp = sub.add_parser("env", help="输出当前 Key 的环境变量语句")
    sp.add_argument("--sh", action="store_true", help="输出 bash/zsh 的 export 语句")
    sp.add_argument("--ps", action="store_true", help="输出 PowerShell 的赋值语句")
    sp.set_defaults(func=cmd_env)

    for name in ("set-key", "set-token"):   # 兼容旧写法，等价于 bind
        sp = sub.add_parser(name, help="等价于 bind：更新并写入环境变量")
        sp.add_argument("key", help="cgw_live_... 形式的自建 Key")
        sp.set_defaults(func=cmd_bind)

    sp = sub.add_parser("config", help="查看生效配置")
    sp.add_argument("action", choices=["show", "path"], nargs="?", default="show")
    sp.set_defaults(func=cmd_config)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except cfgmod.KeyNotBound as exc:
        say(str(exc), err=True)
        return 5
    except cfgmod.ConfigError as exc:
        say(f"配置问题：{exc}", err=True)
        return 2
    except transport.EndpointError as exc:
        say(f"连不上网关：{exc}", err=True)
        say("运行 `cg doctor` 看看具体哪一环不通。", err=True)
        return 3
    except transport.AuthError as exc:
        say(f"密钥被拒绝：{exc}", err=True)
        say("确认 key 是否正确/是否过期。", err=True)
        return 4
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
