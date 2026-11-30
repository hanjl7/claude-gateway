# 配置项参考（用户侧）

正常使用**不需要改任何配置**。想微调（例如想更省钱、想更深入思考）再看这里。

配置文件位置（后者覆盖前者）：

1. skill 自带 `config/default.toml`
2. `./.claude-gateway/config.toml`（项目级）
3. `~/.workbuddy/claude-gateway/config.toml`（用户级）
4. 环境变量

查看当前生效值：`python3 scripts/cg.py config show`（Key 会打码）。

## models —— 用哪个模型

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `default` | `fable` | 新会话默认模型 |
| `main` | `fable` | `per_subconversation` 策略下的基准档 |
| `fallback_chain` | `["fable","sonnet","haiku"]` | 某个模型不可用时的降级顺序 |
| `resolve` | `pinned` | `pinned` 固定版本；`latest` 自动跟随最新 |
| `resolve_ttl_s` | 43200 | `latest` 模式下模型列表缓存 12 小时 |
| `registry.<别名>.id` | 见文件 | 具体版本号；换模型就改这里 |

别名对应关系（`pinned` 时）：

| 别名 | 版本 | 定位 | 参考价（输入/输出，每百万 token） |
| --- | --- | --- | --- |
| `fable` | `claude-fable-5-2` | 旗舰，默认 | $3 / $15 |
| `sonnet` | `claude-sonnet-5-5` | 均衡 | $3 / $15 |
| `opus` | `claude-opus-5-5` | 最难推理 | $15 / $75 |
| `haiku` | `claude-haiku-5-5` | 最快最省 | $1 / $5 |

```toml
# 想让所有人自动跟着上游升级，把这一行改成 "latest"
[models]
resolve = "pinned"
```

## routing —— 怎么挑模型和思考强度

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `strategy` | `per_subconversation` | `per_turn` 每轮可换；`per_subconversation` 主对话保守、独立任务开子对话；`fixed` 不换 |
| `inertia` | 0.15 | 切换模型的门槛，调大更稳更省 |
| `subconv_inertia_multiplier` | 1.5 | 子对话策略下的额外门槛（0.15 × 1.5） |
| `min_turns_between_switches` | 2 | 两次切换最少间隔几轮 |
| `max_switches_per_session` | 3 | 一个会话最多切几次，兜住成本 |
| `respect_explicit_requests` | true | 你说"用 opus""仔细想"就照办 |

## context —— 长对话怎么不崩

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `budget_window` | 200000 | 有效上下文窗口上限（模型支持 1M 也按 20 万压，更稳更省） |
| `compact_at_ratio` | 0.55 | 占比超过这个值就压缩成「状态卡」 |
| `hard_ratio` | 0.80 | 硬阈值 |
| `keep_recent_turns` | 6 | 压缩后保留最近几轮 |
| `state_card_max_tokens` | 900 | 状态卡大小 |
| `compact_model` | `haiku` | 用哪个模型做压缩（越便宜越好） |

## ui —— 输出表现

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `show_routing` | false | 是否打印"这次用了哪个模型"（默认关，免得打扰用户） |
| `stream` | true | 流式输出 |
| `color` | `auto` | `auto` / `always` / `never`，`NO_COLOR` 优先 |

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `CLAUDE_GATEWAY_KEY` | 访问 Key（`cg bind` 自动写入；这是唯一必需项） |
| `CLAUDE_GATEWAY_HOME` | 改会话/缓存的存放目录（默认 `~/.workbuddy/claude-gateway`） |
| `CLAUDE_GATEWAY_STRATEGY` | 覆盖切换策略 |
| `CLAUDE_GATEWAY_MODEL` | 覆盖默认模型 |
| `NO_COLOR` | 关掉彩色输出 |
