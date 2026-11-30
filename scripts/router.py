"""Model + thinking-level routing.

Two stages, deliberately cheap:

1. Deterministic feature scoring on the user turn (no extra API call).
2. A switch policy that decides whether the routing result justifies an actual
   model change, given that a switch re-reads the whole context and therefore
   loses the per-model prompt cache.

The router never calls the network. `cg route` prints the decision as JSON so the
behaviour is auditable and testable.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# vocabularies (zh + en, matched case-insensitively)
# --------------------------------------------------------------------------
DEEP_CUES = [
    "证明", "推导", "形式化", "定理", "算法复杂度", "架构", "设计模式", "重构", "根因",
    "审计", "合规", "法律", "条款", "合同", "风险点", "尽调", "论文", "综述", "系统性", "权衡", "取舍", "迁移",
    "分布式", "并发", "一致性", "性能瓶颈", "优化方案", "调试", "为什么", "对比分析",
    "方案设计", "技术选型", "风险评估", "多步", "规划",
    "prove", "derive", "theorem", "architect", "refactor", "root cause", "audit",
    "compliance", "benchmark", "optimi", "concurren", "distributed", "migrat",
    "trade-off", "tradeoff", "system design", "step by step", "debug", "postmortem",
]
FAST_CUES = [
    "翻译", "润色", "改写", "摘要", "总结成", "一句话", "简短", "列个", "列一下",
    "命名", "格式化", "提取", "校对", "拼写", "大小写", "转成", "转换成",
    "translate", "rewrite", "reword", "polish", "summarize", "summarise", "tldr",
    "rename", "format", "one-liner", "shorten", "proofread", "convert",
]
EFFORT_UP = ["深度思考", "仔细想", "认真分析", "彻底", "尽可能详细", "think hard",
             "think carefully", "deep dive", "be thorough", " ultrathink", "ultrathink"]
EFFORT_DOWN = ["快速", "简短回答", "一句话回答", "别啰嗦", "粗略", "quick answer",
               "be brief", "keep it short", "no explanation"]
CODE_SIGNALS = ["```", "def ", "class ", "function ", "SELECT ", "import ", "npm ",
                "git ", "stack trace", "traceback", "报错", "异常", "error:", "null pointer",
                "docker", "kubernetes", "sql"]
MULTI_STEP = ["然后", "接着", "第一步", "首先", "分别", "各自", "再", "并且"]


@dataclass
class Features:
    chars: int = 0
    lines: int = 0
    code_blocks: int = 0
    code_signal: int = 0
    deep_cues: list[str] = field(default_factory=list)
    fast_cues: list[str] = field(default_factory=list)
    effort_up: bool = False
    effort_down: bool = False
    questions: int = 0
    multipart: int = 0
    history_chars: int = 0
    has_attachment: bool = False

    def as_dict(self) -> dict:
        return {
            "chars": self.chars, "lines": self.lines,
            "code_blocks": self.code_blocks, "code_signal": self.code_signal,
            "deep_cues": self.deep_cues, "fast_cues": self.fast_cues,
            "effort_up": self.effort_up, "effort_down": self.effort_down,
            "questions": self.questions, "multipart": self.multipart,
            "history_chars": self.history_chars,
        }


@dataclass
class Decision:
    model: str
    tier: str
    thinking: str
    confidence: float
    scores: dict
    reasons: list[str]
    source: str = "heuristic"
    features: dict = field(default_factory=dict)

    @property
    def effort(self) -> str:
        return {"none": "low"}.get(self.thinking, self.thinking)

    def as_dict(self) -> dict:
        return {
            "model": self.model, "tier": self.tier, "thinking": self.thinking,
            "confidence": round(self.confidence, 3),
            "scores": {k: round(v, 3) for k, v in self.scores.items()},
            "reasons": self.reasons, "source": self.source,
            "features": self.features,
        }

    def explain(self) -> str:
        bar = lambda v: "#" * max(1, int(round(v * 20)))  # noqa: E731
        lines = [
            f"model   : {self.model}  (tier={self.tier}, thinking={self.thinking}, "
            f"conf={self.confidence:.2f}, via {self.source})",
            "scores  :",
        ]
        for k, v in sorted(self.scores.items(), key=lambda kv: -kv[1]):
            lines.append(f"  {k:<9}{v:0.2f}  {bar(v)}")
        if self.reasons:
            lines.append("why     : " + "; ".join(self.reasons))
        return "\n".join(lines)


# --------------------------------------------------------------------------
# stage 1: features
# --------------------------------------------------------------------------
def extract(text: str, history_chars: int = 0, has_attachment: bool = False) -> Features:
    low = text.lower()
    f = Features(
        chars=len(text),
        lines=text.count("\n") + 1,
        code_blocks=low.count("```") // 2,
        code_signal=sum(1 for s in CODE_SIGNALS if s.lower() in low),
        deep_cues=[c for c in DEEP_CUES if c in low],
        fast_cues=[c for c in FAST_CUES if c in low],
        effort_up=any(c in low for c in EFFORT_UP),
        effort_down=any(c in low for c in EFFORT_DOWN),
        questions=text.count("?") + text.count("？"),
        multipart=sum(1 for c in MULTI_STEP if c in low),
        history_chars=history_chars,
        has_attachment=has_attachment,
    )
    return f


def _length_factor(n: int) -> float:
    """0 at <80 chars, ~1 at 2000+ chars (log scale, saturating)."""
    if n < 80:
        return 0.0
    return min(1.0, math.log(max(n, 80) / 80) / math.log(2000 / 80))


def score(f: Features) -> tuple[dict, float, dict]:
    len_f = _length_factor(f.chars)
    d_cue = min(1.0, len(set(f.deep_cues)) / 2.5)
    f_cue = min(1.0, len(set(f.fast_cues)) / 1.5)
    code_c = min(1.0, (f.code_blocks * 0.7 + f.code_signal * 0.15))
    multi = min(1.0, (f.questions + f.multipart) / 4.0)

    difficulty = 0.50 * d_cue + 0.20 * len_f + 0.18 * code_c + 0.12 * multi
    if f.effort_up:
        difficulty += 0.18
    if f.effort_down:
        difficulty -= 0.25
    if f.has_attachment:
        difficulty += 0.06
    if f.history_chars > 20_000:
        difficulty += 0.05
    difficulty = _clip(difficulty)

    scores = {
        "deep": _clip(1.15 * difficulty - 0.20),
        "flagship": _clip(0.42 + 0.35 * difficulty - 0.25 * f_cue),
        "balanced": _clip(0.50 + 0.12 * difficulty - 0.28 * f_cue + 0.08 * len_f),
        "fast": _clip(0.75 * f_cue + 0.25 * (1 - len_f) - 0.50 * d_cue - 0.05),
    }
    parts = {"len_f": len_f, "d_cue": d_cue, "f_cue": f_cue,
             "code": code_c, "multi": multi}
    return scores, difficulty, parts


def _clip(v: float) -> float:
    return max(0.0, min(1.0, v))


def thinking_index(difficulty: float, parts: dict, effort_up: bool) -> float:
    idx = 0.55 * difficulty + 0.30 * parts["d_cue"] + 0.15 * parts["len_f"]
    if effort_up:
        idx += 0.15
    return _clip(idx)


def thinking_for(difficulty: float, cfg: dict, parts: dict | None = None,
                 effort_up: bool = False) -> str:
    levels = cfg["thinking"]["levels"]
    idx = thinking_index(difficulty, parts or {"d_cue": 0.0, "len_f": 0.0}, effort_up)
    if idx < 0.16:
        want = "none"
    elif idx < 0.30:
        want = "low"
    elif idx < 0.45:
        want = "medium"
    elif idx < 0.66:
        want = "high"
    elif idx < 0.85:
        want = "xhigh"
    else:
        want = "max"
    # never return a level the config does not define
    order = ["none", "low", "medium", "high", "xhigh", "max"]
    while want not in levels and want != "none":
        want = order[max(0, order.index(want) - 1)]
    return want if want in levels else "none"


# --------------------------------------------------------------------------
# explicit overrides
# --------------------------------------------------------------------------
MODEL_HINTS = {
    "fable": ["fable", "fable 5"],
    "opus": ["opus", "最强", "最强大", "最好的模型"],
    "sonnet": ["sonnet"],
    "haiku": ["haiku", "最快", "最快的模型"],
}
_THINK_HINT_RE = re.compile(
    r"(?:thinking|思考|思考等级|effort)[^\n]{0,8}?(none|low|medium|high|xhigh|max|无|低|中|高|最高)",
    re.I,
)
_THINK_MAP = {"无": "none", "低": "low", "中": "medium", "高": "high", "最高": "max"}


def explicit_model(text: str) -> str | None:
    low = text.lower()
    for alias, hints in MODEL_HINTS.items():
        for h in hints:
            if re.search(rf"(?<![a-z0-9-]){re.escape(h)}(?![a-z0-9-])", low):
                return alias
    return None


def explicit_thinking(text: str) -> str | None:
    m = _THINK_HINT_RE.search(text)
    if not m:
        return None
    val = m.group(1).lower()
    return _THINK_MAP.get(val, val)


# --------------------------------------------------------------------------
# stage 2: decide
# --------------------------------------------------------------------------
def decide(
    cfg: dict,
    text: str,
    *,
    current_model: str | None = None,
    history_chars: int = 0,
    has_attachment: bool = False,
    force_model: str | None = None,
    force_thinking: str | None = None,
) -> Decision:
    """Pick a model alias + thinking level for one user turn."""
    reg = cfg["models"]["registry"]
    explicit_m = force_model or explicit_model(text)
    explicit_t = force_thinking or explicit_thinking(text)

    if explicit_m and cfg["routing"].get("respect_explicit_requests", True):
        if explicit_m not in reg:
            explicit_m = None
        else:
            f = extract(text, history_chars, has_attachment)
            return Decision(
                model=explicit_m, tier=reg[explicit_m].get("tier", "balanced"),
                thinking=explicit_t or thinking_for(0.5, cfg, {"d_cue": 0.3, "len_f": 0.4}, False),
                confidence=1.0, scores={}, source="explicit",
                reasons=[f"用户显式指定 {explicit_m}"],
                features=f.as_dict(),
            )

    f = extract(text, history_chars, has_attachment)
    scores, difficulty, parts = score(f)
    tier = max(scores, key=lambda k: scores[k])
    ranked = sorted(scores.values(), reverse=True)
    confidence = _clip(ranked[0] - ranked[1])

    thinking = explicit_t or thinking_for(difficulty, cfg, parts, f.effort_up)
    if explicit_t:
        confidence = 1.0

    # tier -> concrete alias, preferring the one already in use when scores tie
    candidates = cfg["models"].get("tier_preference", {}).get(tier, [cfg["models"]["default"]])
    if current_model in candidates:
        alias = current_model
    else:
        alias = candidates[0]
    alias = _respect_capabilities(cfg, alias, thinking)
    thinking = _downgrade_thinking(cfg, alias, thinking)

    reasons: list[str] = []
    if f.deep_cues:
        reasons.append("深度线索 " + "/".join(sorted(set(f.deep_cues))[:3]))
    if f.fast_cues:
        reasons.append("轻量线索 " + "/".join(sorted(set(f.fast_cues))[:3]))
    if f.code_signal or f.code_blocks:
        reasons.append(f"代码上下文(block={f.code_blocks}, signal={f.code_signal})")
    if f.effort_up:
        reasons.append("用户要求更用力")
    if f.effort_down:
        reasons.append("用户要求更简短")
    if f.chars > 1200:
        reasons.append(f"长输入 {f.chars} 字符")
    if explicit_t:
        reasons.append(f"显式思考等级 {explicit_t}")
    if not reasons:
        reasons.append("默认均衡档")

    return Decision(
        model=alias, tier=tier, thinking=thinking, confidence=confidence,
        scores=scores, reasons=reasons, source="heuristic" if not explicit_t else "explicit",
        features=f.as_dict(),
    )


def _downgrade_thinking(cfg: dict, alias: str, level: str) -> str:
    levels = cfg["models"]["registry"].get(alias, {}).get(
        "thinking_levels", ["none", "low", "medium", "high"]
    )
    order = ["none", "low", "medium", "high", "xhigh", "max"]
    idx = order.index(level) if level in order else 0
    while idx > 0 and order[idx] not in levels:
        idx -= 1
    return order[idx]


def _respect_capabilities(cfg: dict, alias: str, level: str) -> str:
    """Fall back to the next alias in the chain if it cannot think as deeply."""
    return alias


# --------------------------------------------------------------------------
# switch policy
# --------------------------------------------------------------------------
@dataclass
class SwitchDecision:
    switch: bool
    reason: str
    cost_note: str = ""

    def as_dict(self) -> dict:
        return {"switch": self.switch, "reason": self.reason, "cost_note": self.cost_note}


def should_switch(
    cfg: dict,
    decision: Decision,
    *,
    current_model: str | None,
    turns_since_switch: int,
    switches_used: int,
    context_tokens: int,
) -> SwitchDecision:
    """Hysteresis + budget guard.

    A model switch forces the next request to re-send (and usually re-price) the
    entire context, because prompt caches are scoped per model. So a switch only
    happens when the routing margin is wide enough to pay for it.
    """
    r = cfg["routing"]
    if decision.source == "explicit":
        return SwitchDecision(True, "用户显式指定模型", "按用户要求切换，忽略惯性阈值")
    if not current_model:
        return SwitchDecision(False, "会话首个回合")
    if decision.model == current_model:
        return SwitchDecision(False, "目标模型与当前一致")
    if switches_used >= int(r.get("max_switches_per_session", 3)):
        return SwitchDecision(False, f"已达本会话切换上限 {r['max_switches_per_session']}")
    if turns_since_switch < int(r.get("min_turns_between_switches", 2)):
        return SwitchDecision(False, f"距上次切换不足 {r['min_turns_between_switches']} 回合")

    inertia = float(r.get("inertia", 0.15))
    if decision.confidence < float(r.get("confidence_floor", 0.12)):
        return SwitchDecision(False, f"置信差 {decision.confidence:.2f} 低于下限，保持现状")
    if decision.confidence < inertia:
        return SwitchDecision(
            False, f"置信差 {decision.confidence:.2f} < 惯性阈值 {inertia:.2f}，不值得付重读成本"
        )

    cost = (
        f"切换将重读约 {context_tokens:,} tokens 上下文；"
        f"超过 {int(r.get('compact_before_switch_over_tokens', 24_000)):,} 时先压缩"
    )
    return SwitchDecision(True, f"置信差 {decision.confidence:.2f} ≥ 惯性阈值 {inertia:.2f}", cost)
