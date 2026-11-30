# 配置项参考

配置文件位置（按优先级从低到高）：

1. 脚本内置默认值（`scripts/cfg.py` 的 `DEFAULTS`）
2. `$CLAUDE_GATEWAY_CONFIG` 指定的文件
3. `./.claude-gateway/config.toml`（项目级）
4. `~/.workbuddy/claude-gateway/config.toml`（用户级，推荐）
5. 环境变量覆盖

查看当前生效值：`python3 scripts/cg.py config show`（密钥会打码）。

## gateway

| 键 | 默认 | 说明 |
|---|---|---|
| `base_url` | `http://127.0.0.1:7771` | 网关根地址（隧道本端）。必须能响应 `POST {base}{messages_path}` 并返回 JSON；只返回 HTML 的会被判为 `web_spa` |
| `messages_path` | `/v1/messages` | 兼容层路径。网关若挂在子路径（如 `/anthropic/v1/messages`）改这里 |
| `models_path` | `/v1/models` | 用于能力探测与模型列表 |
| `count_tokens_path` | `/v1/messages/count_tokens` | 预留给精确计数；当前用本地估算 |
| `anthropic_version` | `2023-06-01` | 请求头 `anthropic-version` |
| `auth_header` | `x-gw-key` | 本网关用自建 Key；换成别的网关可填 `x-api-key` / `authorization` |
| `api_key_env` | `CLAUDE_GATEWAY_API_KEY` | 环境变量名；`CLAUDE_GATEWAY_KEY` 优先级更高 |
| `api_key_file` | `~/.workbuddy/claude-gateway/api_key` | 内置配置指向 `assets/gateway.key`（公司自建 Key） |
| `timeout_s` | 180 | 单次请求超时；长文生成可调到 600 |
| `connect_timeout_s` | 12 | 探测/建连超时 |
| `max_retries` | 3 | 仅对 429/5xx/网络错误重试 |
| `retry_base_s` | 1.5 | 指数退避基数，识别到 `retry_after` 时优先用它 |
| `verify_tls` | true | 仅内网自签证书时关掉，关掉会同时设 `NODE_TLS_REJECT_UNAUTHORIZED`（CLI 后端） |
| `send_temperature` | false | 新一代模型拒收 `temperature`（400）；默认不发，遇到老网关再打开 |

## transport / transport.tunnel

| 键 | 默认 | 说明 |
|---|---|---|
| `mode` | `direct` | `direct` 直连；`tunnel` 强制走隧道；`auto` 先探测直连，非 API 则自动起隧道 |
| `probe_cache_s` | 600 | 能力探测结果缓存时长，避免每次 `ask` 都多一次 RTT |
| `tunnel.host_name` / `host_alias` | `104.233.200.184` / `proya-qa-old` | 跳板机 |
| `tunnel.port` | 52047 | SSH 端口 |
| `tunnel.user` | `proya-mail-ops` | 登录用户 |
| `tunnel.identity_file` | `~/.ssh/id_rsa` | 私钥路径 |
| `tunnel.remote_host` / `remote_port` | `127.0.0.1` / 7771 | **从跳板机视角**看网关在哪（当前是机上 nginx） |
| `tunnel.local_port` | 7771 | 本地监听端口；被占用就换一个，同时改 `base_url` |
| `tunnel.auto_start` | true | `ask` 时隧道没起就自动拉起 |
| `tunnel.keepalive_s` | 30 | `ServerAliveInterval`，断线自愈 |

隧道只做 `ssh -N -L`，不执行远端命令。PID 记录在 `~/.workbuddy/claude-gateway/tunnel.json`。

## backend

| 键 | 默认 | 说明 |
|---|---|---|
| `kind` | `http` | `http` 纯标准库直连（推荐，零依赖）；`cli` 复用本机 `claude`；`auto` 有则用 cli |
| `claude_bin` | `shutil.which:claude` | 支持绝对路径或 `shutil.which:名字` |
| `permission_mode` | `default` | 透传给 CLI |
| `allowed_tools` | `[]` | 空 = 只读（默认禁用 Bash/Edit/Write） |
| `append_system_prompt` | `""` | 追加到系统提示 |
| `extra_args` | `[]` | 透传任意 CLI 参数 |
| `timeout_s` | 600 | CLI 整体超时 |

> `cli` 后端依赖本机已安装 Claude Code，适合技术用户；企业管理人员默认走 `http`，不需要装任何东西。

## models

| 键 | 默认 | 说明 |
|---|---|---|
| `default` | `fable` | 新会话的起始模型 |
| `main` | `fable` | `per_subconversation` 下主对话锁定的模型 |
| `send` | `id` | 原生 Messages API 只认完整 ID（发 `fable` 会 404）。网关若做别名映射再改 `alias` |
| `resolve` | `latest` | `latest`：每次按网关模型列表解析最新版本；`pinned`：固定用 `registry.<alias>.id` |
| `resolve_ttl_s` | 43200 | 解析结果缓存 12 小时，避免每次调用都查列表 |
| `fallback_chain` | `["fable","sonnet","haiku"]` | 遇到模型 404/400 时的降级顺序 |
| `tier_preference` | 见下 | 档位 → 别名优先级 |
| `registry.<alias>` | — | `line`（对应网关的 line 字段）/ `alias` / `id`（兜底）/ `tier` / `context_window` / `max_output` / `thinking_levels` / `input_cost` / `output_cost` |

`resolve = "latest"` 时，`context_window` / `max_output` 也会被网关返回的
`max_input_tokens` / `max_tokens` 覆盖，因此新模型上线后窗口大小自动跟着变。

档位映射默认值：

```toml
[models.tier_preference]
fast = ["haiku"]
balanced = ["sonnet", "fable"]
flagship = ["fable", "opus"]
deep = ["opus", "fable"]
```

新增模型：在 `registry` 里加一段，并把别名放进某个档位的偏好链即可，无需改代码。

## thinking

| 键 | 默认 | 说明 |
|---|---|---|
| `levels.<name>.effort` | low/medium/high/xhigh/max | 给 CLI 的 `--effort` |
| `levels.<name>.budget` | 0/1024/4096/12000/20000/32000 | 给原生 API 的 `thinking.budget_tokens` |
| `min_output_headroom` | 1024 | 预算必须比 `max_tokens` 至少小这么多，否则不发 thinking |
| `default_max_tokens` | 8192 | 未指定时的输出上限 |

## routing

| 键 | 默认 | 说明 |
|---|---|---|
| `strategy` | `per_subconversation` | 见 SKILL.md「切换模型的两条路」 |
| `inertia` | 0.15 | 切换所需的最小置信差。调大=更稳更省，调小=更贴任务 |
| `subconv_inertia_multiplier` | 1.5 | `per_subconversation` 下门槛 = `inertia ×` 该系数（默认 0.225） |
| `confidence_floor` | 0.12 | 低于此值一律不切 |
| `min_turns_between_switches` | 2 | 两次切换之间的最小回合数 |
| `max_switches_per_session` | 3 | 会话内切换上限，兜底成本 |
| `compact_before_switch_over_tokens` | 24000 | 超过就先压缩再切 |
| `respect_explicit_requests` | true | 用户点名模型/思考等级时照办 |

## context

| 键 | 默认 | 说明 |
|---|---|---|
| `autocompact` | `auto` | 透传给 CLI 的 `--autocompact`；`auto` 或 `100k`/`200k` |
| `budget_window` | 200000 | 有效窗口 = `min(模型能力, 该值)`。fable 支持 1M，但按 20 万压更稳更省 |
| `compact_at_ratio` | 0.55 | 触发压缩的上下文占比 |
| `hard_ratio` | 0.80 | 硬阈值，超过必须压缩或开新会话 |
| `keep_recent_turns` | 6 | 压缩后保留的最近轮数 |
| `state_card_max_tokens` | 900 | 状态卡上限 |
| `child_brief_max_tokens` | 1200 | 子对话启动简报上限 |
| `compact_model` | `haiku` | 压缩用哪个模型 |
| `cache_ttl` | `1h` | 提示缓存档位 |
| `auto_new_conversation` | true | 硬阈值后是否自动开新会话 |

## ui

| 键 | 默认 | 说明 |
|---|---|---|
| `show_routing` | true | 是否在 stderr 打印路由解释 |
| `stream` | true | 流式输出 |
| `color` | `auto` | `auto`/`always`/`never`，`NO_COLOR` 优先 |

## 环境变量

| 变量 | 作用 |
|---|---|
| `CLAUDE_GATEWAY_API_KEY` | 密钥（优先级最高） |
| `CLAUDE_GATEWAY_BASE_URL` / `ANTHROPIC_BASE_URL` | 覆盖网关地址 |
| `CLAUDE_GATEWAY_STRATEGY` | 覆盖切换策略 |
| `CLAUDE_GATEWAY_MODEL` | 覆盖默认模型 |
| `CLAUDE_GATEWAY_TRANSPORT` | 覆盖传输模式 |
| `CLAUDE_GATEWAY_TUNNEL_PORT` | 覆盖本地隧道端口 |
| `CLAUDE_GATEWAY_HOME` | 覆盖状态目录（测试用） |
| `CLAUDE_GATEWAY_CONFIG` | 指定配置文件 |
