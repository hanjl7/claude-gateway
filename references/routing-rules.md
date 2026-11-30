# 模型与思考等级选择规则

目标是"用最便宜但够用的模型"。整套判定跑在本地，零额外 API 调用、零延迟成本，因此可以每轮都算。

## 一、特征抽取（`router.extract`）

| 特征 | 来源 |
|---|---|
| `chars` / `lines` | 输入长度 |
| `code_blocks` | ` ``` ` 数量 ÷ 2 |
| `code_signal` | `def`/`class`/`SELECT`/`traceback`/`报错`/`docker`… 命中数 |
| `deep_cues` | 架构、设计模式、重构、根因、审计、合规、法律、条款、合同、尽调、论文、权衡、迁移、分布式、并发、一致性、性能瓶颈、调试、为什么、方案设计、技术选型、风险评估、prove、derive、architect、root cause、benchmark、trade-off… |
| `fast_cues` | 翻译、润色、改写、摘要、一句话、命名、格式化、提取、校对、转成、translate、rewrite、summarize、tldr、rename、format、proofread… |
| `effort_up` | 深度思考、仔细想、认真分析、彻底、尽可能详细、think hard、deep dive、ultrathink |
| `effort_down` | 快速、简短回答、别啰嗦、粗略、quick answer、be brief |
| `questions` / `multipart` | 问号数 + "首先/然后/分别/再"等分段词 |
| `history_chars` | 已有上下文长度（>20k 加一点难度分） |

## 二、打分

先把特征归一化到 0–1：

```
len_f = min(1, log(chars/80) / log(2000/80))      # 80 字以下为 0，2000 字饱和
d_cue = min(1, 去重后 deep 线索数 / 2.5)
f_cue = min(1, 去重后 fast 线索数 / 1.5)
code  = min(1, code_blocks*0.7 + code_signal*0.15)
multi = min(1, (问号+分段词) / 4)
```

综合难度：

```
difficulty = 0.50*d_cue + 0.20*len_f + 0.18*code + 0.12*multi
           + 0.18(要求更用力) - 0.25(要求更简短)
           + 0.06(带附件) + 0.05(历史>20k)
```

四个档位各自得分：

```
deep      = 1.15*difficulty - 0.20
flagship  = 0.42 + 0.35*difficulty - 0.25*f_cue
balanced  = 0.50 + 0.12*difficulty - 0.28*f_cue + 0.08*len_f
fast      = 0.75*f_cue + 0.25*(1-len_f) - 0.50*d_cue - 0.05
```

取最高者为 `tier`，`confidence = 第一名 - 第二名`。

关键设计：`flagship` 的基线 0.42 高于 `balanced` 的 0.50？不，低于。但旗舰档有 `+0.35*difficulty` 的斜率，所以只要有一点难度就会反超 —— 这就是"默认 fable，但简单活让位给 haiku/sonnet"的机制。

## 三、档位 → 模型

```
fast      -> haiku
balanced  -> sonnet, fable
flagship  -> fable, opus
deep      -> opus, fable
```

取该档偏好链第一个；若当前模型就在链里则保持不变（减少无谓切换）。

注意这里得到的是**逻辑名**（`fable`），真正发出去的 id 由 `resolver` 在运行时解析成
网关当前最新的版本，所以路由规则不会因为模型升级而过时。

## 四、思考等级

```
think_index = 0.55*difficulty + 0.30*d_cue + 0.15*len_f (+0.15 若要求更用力)
```

| think_index | 等级 | 典型场景 |
|---|---|---|
| < 0.16 | `none` | 翻译、改写、格式转换 |
| < 0.30 | `low` | 名词解释、简单问答 |
| < 0.45 | `medium` | 常规分析、写稿 |
| < 0.66 | `high` | 代码调试、方案评审、合同风险 |
| < 0.84 | `xhigh` | 多约束架构设计 |
| ≥ 0.84 | `max` | 形式化证明、极难推理 |

最后按模型能力裁剪：`registry.<alias>.thinking_levels` 里没有的等级向下取最近可用值（haiku 只有 `none`）。

## 五、显式指令优先

用户原话里出现 `opus` / `fable` / `sonnet` / `haiku` / "最强" / "最快"，或 `thinking high` / "深度思考" 之类，直接采用，`source = "explicit"`，并**绕过**切换策略的一切门槛。

## 六、实测样例

| 输入 | 模型 | 档位 | 思考 | 置信 |
|---|---|---|---|---|
| 把这句话翻译成英文：今天下雨 | haiku | fast | none | 0.39 |
| 解释一下什么是现金流 | sonnet | balanced | none | 0.08 |
| 评审一下这份采购合同的付款条款风险 | fable | flagship | high | 0.01 |
| 请设计一个支持百万并发的分布式任务调度架构，说明一致性权衡，并证明失败恢复下的正确性 | fable | flagship | high | 0.03 |

注意后两条置信度很低（0.01/0.03）——这是**有意保守**：说明"旗舰和均衡打得很近"，此时在 `per_turn` 策略下不会触发切换，避免为 0.01 的分差付一次全量重读。

## 七、调参建议

| 症状 | 调整 |
|---|---|
| 简单任务还是走 fable | 把 `flagship` 基线下调，或增加 `fast_cues` |
| 老是在 sonnet/opus 之间跳 | 提高 `inertia`（0.2–0.25）、提高 `min_turns_between_switches` |
| 该深度思考却只给 low | 降低 `thinking` 阈值，或在 `DEEP_CUES` 补业务词 |
| 成本太高 | 把 `per_turn` 换成 `per_subconversation`，或把 `balanced` 提到 `flagship` 前面 |

用 `python3 scripts/cg.py route "一句话"` 可以离线验证任意一句话的判定，不产生费用。
