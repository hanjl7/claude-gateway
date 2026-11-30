# 上下文管理方案

## 问题定义

换模型时，下一次请求要把整段历史重新发一遍；而 Anthropic 的 prompt cache 是**按模型隔离**的，换过去之后原来的缓存一条都用不上，等于按全价重新计费。一条 6 万 token 的对话，切换一次就多花约 6 万输入 token 的钱，还多等几秒首字延迟。

所以"省上下文"不是省磁盘，是省**每次请求要重发的 token**。

## 三级机制

```
第 1 级：提示缓存       同模型内重读 -> 几乎免费
第 2 级：状态卡压缩     跨模型/长对话 -> 从 6 万降到 900
第 3 级：开子对话       任务隔离 -> 主对话完全不动
```

### 第 1 级：提示缓存

- HTTP 后端给 `system` 块打 `cache_control: {"type": "ephemeral"}`。
- 系统提示 = 固定指令 + 状态卡，状态卡只在压缩时变化，因此连续多轮都能命中。
- 前提：**不要每轮改系统提示**。这也是主对话锁定模型的原因之一。

### 第 2 级：状态卡压缩

触发条件（任一）：

- 上下文占模型窗口 ≥ `context.compact_at_ratio`（默认 55%）；
- 上下文 ≥ `context.hard_ratio`（80%）——必须压，压完仍不够就开新会话；
- 即将切换模型，且上下文 > `routing.compact_before_switch_over_tokens`（默认 24k）。

状态卡是**结构化 Markdown**，不是散文：

```markdown
## 目标
## 硬约束与偏好
## 已确定的决策
## 关键事实与产出
## 未决问题
## 下一步
```

为什么固定结构：换模型后可读、可 diff、可人工纠正，且不会被下一个模型"重新演绎"成别的意思。

生成方式两级：

1. 首选 `context.compact_model`（默认 haiku）按固定 system prompt 生成，限制在 `state_card_max_tokens`；
2. 失败（限流/超时/模型不存在）→ **确定性抽取**：保留首轮目标、含"决定/结论/必须/禁止"的行、文件路径、以问号结尾的未决项。永不阻塞对话。

压缩后正在使用的消息列表变成：

```
[system] 你是一个助手…（+ 状态卡）
[system] 早期对话已折叠进状态卡
[user]   …最近 6 轮…
[assistant] …
```

原始 transcript 完整保留在 `sessions/<id>/transcript.jsonl`，只追加不重写；压缩前的快照存 `artifacts/state_card_<ts>.md`。

### 第 3 级：开子对话

`--child "<子任务>"` 时：

1. 父对话产出一张状态卡（没有就用抽取式）；
2. 子会话的系统提示 = `CHILD_BRIEF`（父状态卡 + 子任务 + 交付要求）；
3. 子会话按路由自由选模型（可以更便宜，也可以更强），**不碰父对话的上下文**；
4. 结束后把子对话结论作为一条 `role=child` 的摘要写回父对话，不搬 transcript。

```
父对话（fable，锁定）          子对话（按任务路由）
   ├── 历史 …                    ├── 父状态卡
   ├── 用户：独立核算差旅预算      ├── 子任务：核算差旅预算
   ├── [child] 结论：…12.4 万     └── 模型：sonnet / thinking=medium
   └── 继续主线
```

代价：子对话看不到父对话的细节，只见状态卡。所以 `child_brief` 要求"不确定就标注未确认"，避免它编造父上下文。

## 会话存储

```
~/.workbuddy/claude-gateway/
├── api_key                         0600
├── config.toml
├── active.json                     当前会话指针
├── models.json                    模型列表缓存（resolve=latest 时）
└── sessions/<id>/
    ├── session.json                可变状态：模型、用量、状态卡、父/子、切换计数
    ├── transcript.jsonl            只追加的完整记录
    └── artifacts/state_card_*.md   压缩快照
```

`session show --json` 可读到 `state_card`、`compactions`、`switches`、`context_tokens`；`session export` 导成 Markdown 给人看。

## 成本守恒检查

一次 30 轮的对话（每轮约 2k token 增量），三种策略的输入 token 量级：

| 策略 | 大致输入量 | 说明 |
|---|---|---|
| 每轮都换模型 | 30 × 平均 30k ≈ 900k | 缓存全废，最贵 |
| per_turn + 惯性阈值 | ≈ 180k + 3 次切换 ≈ 240k | 只有真正值得时才付重读 |
| per_subconversation | ≈ 180k + 子对话简要 2k | 主对话一次都不重读 |

数字是量级估算，用来向用户解释"为什么默认不每轮换模型"。

## 已知取舍

- **压缩有损**：状态卡会丢细节。所以原文永远留盘，需要时可 `session export` 回看。
- **子对话隔离**：父对话的临时约定可能没进状态卡，子对话会问或标注未确认。
- **估算而非精确计数**：`estimate_tokens` 按 CJK≈1 token/字、ASCII≈3.6 字符/token 估算，用于阈值判断足够；要精确可接 `/v1/messages/count_tokens`。
