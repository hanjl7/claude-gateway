"""Offline end-to-end tests: mock gateway + the real CLI, no network, no key.

    python3 tests/test_flow.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
CG = SKILL / "scripts" / "cg.py"

sys.path.insert(0, str(SKILL / "scripts"))
import mock_gateway  # noqa: E402  (same folder)


class Env:
    def __init__(self, tmp: Path, base: str, extra: dict | None = None,
                 extra_toml: str = ""):
        self.tmp = tmp
        self.base = base
        self.extra = extra or {}
        self.extra_toml = extra_toml

    def cfg_text(self, port_only: bool = False) -> str:
        d = {
            "gateway": {"base_url": self.base, "max_retries": 1,
                        "auth_header": "x-api-key", "tls_ca_file": ""},
            "transport": {"mode": "direct"},
            "backend": {"kind": "http"},
            "routing": {"strategy": "per_turn", "inertia": 0.15},
            "context": {"compact_at_ratio": 0.55, "hard_ratio": 0.80,
                        "keep_recent_turns": 4},
        }
        # merge extras naively (two levels)
        for k, v in self.extra.items():
            d.setdefault(k, {}).update(v)
        lines = []
        for section, body in d.items():
            lines.append(f"[{section}]")
            for k, v in body.items():
                if isinstance(v, list):
                    lines.append(f'{k} = {json.dumps(v)}')
                elif isinstance(v, dict):
                    continue
                elif isinstance(v, str):
                    lines.append(f'{k} = "{v}"')
                else:
                    lines.append(f"{k} = {v}")
            lines.append("")
        return "\n".join(lines) + "\n" + self.extra_toml

    def run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["CLAUDE_GATEWAY_HOME"] = str(self.tmp)
        env["CLAUDE_GATEWAY_CONFIG"] = str(self.tmp / "config.toml")
        env["CLAUDE_GATEWAY_API_KEY"] = "test-key"
        env["NO_COLOR"] = "1"
        (self.tmp / "config.toml").write_text(self.cfg_text(), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(CG), *args],
            env=env, capture_output=True, text=True, input=stdin, timeout=90,
        )


class Base(unittest.TestCase):
    def setUp(self):
        self.srv = mock_gateway.serve(0)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.tmp = Path(tempfile.mkdtemp(prefix="cgtest-"))
        mock_gateway.REQUESTS.clear()

    def tearDown(self):
        self.srv.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, extra_toml: str = "", **extra) -> Env:
        return Env(self.tmp, self.base, extra, extra_toml)


class TestRouting(unittest.TestCase):
    def _cfg(self):
        import cfg as cfgmod
        return cfgmod.load_config(str(SKILL / "config" / "config.example.toml")) \
            if (SKILL / "config" / "config.example.toml").is_file() else cfgmod.load_config()

    def test_light_task_goes_cheap(self):
        import router
        d = router.decide(self._cfg(), "把这句话翻译成英文：今天下雨")
        self.assertEqual(d.tier, "fast", d.as_dict())
        self.assertIn(d.thinking, ("none", "low"))

    def test_deep_task_goes_deep(self):
        import router
        text = ("请设计一个支持百万并发的分布式任务调度架构，说明一致性权衡，"
                "并证明你的方案在失败恢复下的正确性。")
        d = router.decide(self._cfg(), text)
        self.assertIn(d.tier, ("deep", "flagship"), d.as_dict())
        self.assertIn(d.thinking, ("high", "xhigh", "max"))

    def test_explicit_model_wins(self):
        import router
        d = router.decide(self._cfg(), "随便聊聊，用 opus 回答")
        self.assertEqual(d.model, "opus")
        self.assertEqual(d.source, "explicit")

    def test_switch_needs_margin(self):
        import router, cfg as cfgmod
        cfg = cfgmod.load_config()
        weak = router.Decision(model="opus", tier="deep", thinking="high",
                               confidence=0.05, scores={}, reasons=[])
        sw = router.should_switch(cfg, weak, current_model="sonnet",
                                  turns_since_switch=5, switches_used=0,
                                  context_tokens=10_000)
        self.assertFalse(sw.switch)

        strong = router.Decision(model="opus", tier="deep", thinking="high",
                                 confidence=0.6, scores={}, reasons=[])
        sw2 = router.should_switch(cfg, strong, current_model="sonnet",
                                   turns_since_switch=5, switches_used=0,
                                   context_tokens=10_000)
        self.assertTrue(sw2.switch)

    def test_switch_limits(self):
        import router, cfg as cfgmod
        cfg = cfgmod.load_config()
        d = router.Decision(model="opus", tier="deep", thinking="high",
                            confidence=0.9, scores={}, reasons=[])
        self.assertFalse(router.should_switch(
            cfg, d, current_model="sonnet", turns_since_switch=5,
            switches_used=99, context_tokens=1).switch)
        self.assertFalse(router.should_switch(
            cfg, d, current_model="sonnet", turns_since_switch=0,
            switches_used=0, context_tokens=1).switch)


class TestEndToEnd(Base):
    def test_doctor_ok(self):
        r = self.env().run("doctor")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("可以正常使用", r.stdout)

    def test_ask_records_session(self):
        e = self.env()
        r = e.run("ask", "你好")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("MOCK[", r.stdout)
        r2 = e.run("session", "list")
        self.assertIn("2轮", r2.stdout)

    def test_streaming_path(self):
        r = self.env().run("ask", "讲个笑话")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip())

    def test_model_fallback_on_404(self):
        extra = ('[models]\nsend = "id"\ndefault = "fable"\n'
                 'fallback_chain = ["fable", "haiku"]\n\n'
                 '[models.registry.fable]\nid = "claude-missing-1"\n')
        r = self.env(extra_toml=extra).run("ask", "测试降级")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("claude-haiku-5-5", r.stdout)

    def test_compaction_triggers_and_folds(self):
        tiny = "\n".join(
            f'[models.registry.{a}]\ncontext_window = 4\ncontext_window = 4'
            for a in ("fable", "sonnet", "opus", "haiku")
        ).replace("context_window = 4\ncontext_window = 4", "context_window = 4")
        e = self.env(extra_toml=tiny, context={"keep_recent_turns": 2})
        e.run("ask", "第一轮问题")
        r = e.run("ask", "第二轮问题")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = e.run("session", "show", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertGreaterEqual(data["compactions"], 1, data)
        sess = json.loads((self.tmp / "sessions" / data["id"] / "session.json").read_text())
        self.assertTrue(sess["state_card"])
        self.assertIn("## 目标", sess["state_card"])

    def test_child_conversation(self):
        e = self.env()
        e.run("ask", "父对话第一句：我们在做年度预算")
        r = e.run("ask", "独立算一下差旅预算", "--child", "算差旅预算")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tree = e.run("session", "tree")
        self.assertIn("└", tree.stdout)

    def test_route_dry_run(self):
        r = self.env().run("route", "帮我翻译这句话", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["decision"]["tier"], "fast")

    def test_auth_failure_is_clear(self):
        env = os.environ.copy()
        env.update({
            "CLAUDE_GATEWAY_HOME": str(self.tmp),
            "CLAUDE_GATEWAY_CONFIG": str(self.tmp / "config.toml"),
            "CLAUDE_GATEWAY_API_KEY": "wrong-key",
            "NO_COLOR": "1",
        })
        (self.tmp / "config.toml").write_text(Env(self.tmp, self.base).cfg_text(),
                                              encoding="utf-8")
        r = subprocess.run([sys.executable, str(CG), "ask", "hi"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("密钥", r.stderr)


class TestWebSpaDetection(unittest.TestCase):
    def test_html_endpoint_not_treated_as_api(self):
        import transport
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Spa(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = b"<!DOCTYPE html><html><body>app</body></html>"
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Spa)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        import cfg as cfgmod
        p = transport.probe(base, cfgmod.load_config())
        srv.shutdown()
        self.assertFalse(p["ok"])
        self.assertEqual(p["reason"], "web_spa")


if __name__ == "__main__":
    unittest.main(verbosity=2)
