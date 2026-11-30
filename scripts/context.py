"""Context budgeting, compaction ("state card") and child-conversation seeding.

Why this exists
---------------
Switching models in the middle of a conversation forces the next request to
re-send the whole history, and Anthropic prompt caches are scoped per model, so
the switch is paid at full input price. Compacting *before* a switch turns a long
transcript into a short, self-contained card that any model can pick up.

The card is deliberately structured Markdown, not free-form prose: it survives
round-trips through different models, it is diffable, and a human can correct it.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from sessions import Session, Turn

CARD_TEMPLATE = """## 目标
{goal}

## 硬约束与偏好
{constraints}

## 已确定的决策
{decisions}

## 关键事实与产出
{facts}

## 未决问题
{open}

## 下一步
{next}
"""

COMPACT_SYSTEM = """你是上下文压缩器。把给定对话压缩成一份"状态卡"，供另一个模型在没有任何历史的情况下无缝接手。

规则：
1. 只保留影响后续决策的信息：目标、硬约束、已定方案、关键事实/数据/文件路径、未决问题、下一步。
2. 丢弃寒暄、重复解释、被否决的中间方案（除非否决理由本身重要）。
3. 保留专有名词、数字、标识符、路径、命令的原样，不要翻译或改写。
4. 不要编造对话里没有的信息；不确定就写"未确认"。
5. 输出严格使用给定的小节标题，每节用短横线列表，总长不超过 {budget} tokens。
6. 只输出状态卡本身，不要前言、不要代码块包裹。"""


# --------------------------------------------------------------------------
# token estimation
# --------------------------------------------------------------------------
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def estimate_tokens(text: str) -> int:
    """Cheap, dependency-free estimate: ~1 token/CJK char, ~1 token/3.6 ASCII chars."""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    other = len(text) - cjk
    return int(cjk * 0.95 + other / 3.6) + 1


def window_of(cfg: dict, alias: str) -> int:
    """Effective window = min(model capability, configured budget).

    A 1M-token model still gets compacted at `budget_window` (default 200k):
    past that, latency and cost grow faster than answer quality.
    """
    spec = cfg["models"]["registry"].get(alias, {})
    cap = int(spec.get("context_window", 200_000))
    budget = cfg.get("context", {}).get("budget_window")
    return min(cap, int(budget)) if budget else cap


def ratio_of(cfg: dict, session: Session) -> float:
    win = window_of(cfg, session.model or cfg["models"]["default"])
    used = session.context_tokens
    return used / max(1, win)


def should_compact(cfg: dict, session: Session) -> tuple[bool, float, str]:
    r = ratio_of(cfg, session)
    c = cfg["context"]
    if r >= float(c["hard_ratio"]):
        return True, r, f"上下文占用 {r:.0%} ≥ 硬阈值 {float(c['hard_ratio']):.0%}"
    if r >= float(c["compact_at_ratio"]):
        return True, r, f"上下文占用 {r:.0%} ≥ 压缩阈值 {float(c['compact_at_ratio']):.0%}"
    return False, r, ""


# --------------------------------------------------------------------------
# compaction
# --------------------------------------------------------------------------
def _fit_transcript(session: Session, budget_tokens: int, keep_recent: int) -> str:
    """Render as much recent transcript as fits, newest first, then re-order."""
    chunks: list[str] = []
    total = 0
    turns = [t for t in session.turns if t.role in ("user", "assistant")]
    for i, t in enumerate(reversed(turns)):
        who = "用户" if t.role == "user" else "助手"
        block = f"[{i + 1}｜{who}｜{t.model or '-'}]\n{t.text.strip()}"
        n = estimate_tokens(block)
        if total + n > budget_tokens and len(chunks) >= keep_recent:
            break
        chunks.append(block)
        total += n
    return "\n\n".join(reversed(chunks))


def build_state_card(
    cfg: dict,
    session: Session,
    *,
    backend=None,
    budget_tokens: int | None = None,
    reason: str = "",
) -> str:
    """Produce the state card. Uses the cheap model when a backend is available,
    otherwise falls back to deterministic extraction (never fails)."""
    c = cfg["context"]
    budget = int(budget_tokens or c.get("state_card_max_tokens", 900))
    prior = (session.state_card or "").strip()
    transcript = _fit_transcript(session, budget * 4, int(c.get("keep_recent_turns", 6)))

    if backend is not None:
        prompt = []
        if prior:
            prompt.append("已有状态卡（可继承，需要时更新）：\n" + prior)
        prompt.append("待压缩的对话片段（按时间顺序，末尾最新）：\n" + transcript)
        prompt.append("请输出更新后的状态卡。")
        try:
            text = backend.complete(
                model=cfg["context"].get("compact_model", "haiku"),
                system=COMPACT_SYSTEM.format(budget=budget),
                prompt="\n\n".join(prompt),
                max_tokens=budget + 400,
                thinking="none",
            )
            card = _normalize_card(text, budget)
            if card:
                return card
        except Exception as exc:  # compaction must never block the conversation
            session.notes.append(f"LLM compaction failed, used extractive fallback: {exc}")

    return _extractive_card(session, prior, budget)


def _normalize_card(text: str, budget: int) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\n?|```$", "", text, flags=re.M).strip()
    if len(text) < 40:
        return ""
    if "## 目标" not in text:
        text = "## 目标\n" + text
    # hard cap: trim from the tail so the newest facts survive
    limit = int(budget * 3.6)
    return text[:limit].rstrip()


_DECISION_RE = re.compile(r"(决定|结论|采用|选定|定稿|必须|不能|禁止|约束|要求|final|decided|must|shall)", re.I)
_PATH_RE = re.compile(r"((?:~|/|\./)[\w./\-]{2,}|[\w\-]+\.(?:py|ts|tsx|js|json|toml|yaml|yml|md|sql|sh))")


def _extractive_card(session: Session, prior: str, budget: int) -> str:
    """Deterministic fallback: keep goals, constraint/decision lines, paths, questions."""
    users = [t for t in session.turns if t.role == "user"]
    goal = ""
    if users:
        goal = users[0].text.strip().splitlines()[0][:300] if users[0].text.strip() else ""
    recent_goal = users[-1].text.strip()[:300] if users else ""

    decisions, facts, open_q, paths = [], [], [], set()
    for t in session.turns[-40:]:
        for line in t.text.splitlines():
            line = line.strip(" -*\t")
            if not line:
                continue
            if _DECISION_RE.search(line) and len(decisions) < 8:
                decisions.append(line[:200])
            for p in _PATH_RE.findall(line):
                paths.add(p)
            if line.endswith(("?", "？")) and len(open_q) < 6:
                open_q.append(line[:160])
    facts = [f"涉及文件/路径: {', '.join(sorted(paths)[:12])}"] if paths else []
    if session.usage_total:
        facts.append(
            f"累计 tokens: in={session.usage_total.get('input_tokens', 0)}, "
            f"out={session.usage_total.get('output_tokens', 0)}"
        )

    card = CARD_TEMPLATE.format(
        goal="\n".join(filter(None, [f"- 初始目标: {goal}" if goal else "",
                                     f"- 当前焦点: {recent_goal}" if recent_goal else ""]))
        or "- 未确认",
        constraints="\n".join(f"- {d}" for d in decisions[:4]) or "- 无显式约束记录",
        decisions="\n".join(f"- {d}" for d in decisions) or "- 暂无",
        facts="\n".join(f"- {f}" for f in facts) or "- 暂无",
        open="\n".join(f"- {q}" for q in open_q) or "- 暂无",
        next="- 继续当前任务；如需细节请回看 transcript.jsonl",
    )
    if prior:
        card = prior.strip() + "\n\n<!-- 增量更新 -->\n" + card
    limit = int(budget * 3.6)
    return card[:limit].rstrip()


def compact_session(cfg: dict, session: Session, *, backend=None, reason: str = "") -> str:
    """Compact in place: fold the older half of the transcript into the card."""
    keep = int(cfg["context"].get("keep_recent_turns", 6))
    card = build_state_card(cfg, session, backend=backend, reason=reason)
    session.state_card = card
    session.compactions += 1
    session.turns.append(
        Turn(role="system", text=card, kind="compaction",
             meta={"reason": reason,
                   "folded_turns": max(0, len(session.turns) - keep),
                   "kept_recent": keep})
    )
    # Drop the text of folded turns from the *working* history but keep them in
    # transcript.jsonl on disk -- nothing is lost, only the request shrinks.
    if len(session.turns) > keep + 2:
        keep_turns = session.turns[-keep:]
        session.turns = [Turn(role="system", text="[compacted] 早期对话已折叠进状态卡",
                              kind="compaction", meta={"placeholder": True})] + keep_turns
    return card


# --------------------------------------------------------------------------
# child conversations
# --------------------------------------------------------------------------
CHILD_BRIEF = """你是一个子对话，独立承担父对话派发的子任务。你没有父对话的完整历史。

## 父对话状态
{card}

## 你的子任务
{task}

## 交付要求
- 只做这个子任务，不要扩展范围。
- 结束时输出：结论 / 关键证据或文件路径 / 对父对话的影响或后续建议。
- 不确定的地方明确标注"未确认"，不要猜测父对话的上下文。
"""


def child_brief(cfg: dict, parent: Session, task: str) -> str:
    budget = int(cfg["context"].get("child_brief_max_tokens", 1200))
    card = (parent.state_card or "").strip()
    if not card or estimate_tokens(card) > budget:
        card = _extractive_card(parent, "", budget)
    return CHILD_BRIEF.format(card=card, task=task.strip())


def child_result_turn(child: Session, digest: str) -> Turn:
    """What the parent records after a child finishes: a digest, not a transcript."""
    return Turn(
        role="child", text=digest.strip(), kind="child_result", model=child.model,
        meta={"child_id": child.id, "child_turns": len(child.turns),
              "child_tokens": child.context_tokens},
    )
