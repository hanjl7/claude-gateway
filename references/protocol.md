# 协议与实现细节

排查问题、接新网关、或要给后端加功能时看这份。

## 1. 请求

```
POST {gateway.base_url}{gateway.messages_path}
content-type: application/json
accept: application/json | text/event-stream
anthropic-version: 2023-06-01
x-api-key: <key>            # 或 gateway.auth_header = "authorization" 时用 Bearer
```

最小请求体：

```json
{
  "model": "claude-fable-5-2",
  "max_tokens": 8192,
  "system": [{"type": "text", "text": "…", "cache_control": {"type": "ephemeral"}}],
  "messages": [{"role": "user", "content": "…"}],
  "thinking": {"type": "enabled", "budget_tokens": 12000},
  "temperature": 1.0
}
```

约束：

- 开了 `thinking` 时 `temperature` 必须是 `1.0`，且 `budget_tokens < max_tokens - min_output_headroom`，否则不发 `thinking`。
- `model` 必须是完整 ID（`claude-fable-5-2`），`fable` 这类别名只存在于 Claude Code CLI。
- 新一代模型拒收 `temperature`（400 `temperature is deprecated`），客户端默认不发，并在收到该错误时自动剥离重试一次。
- `messages` 必须 `user` 开头、角色交替、非空。`llm._sanitize_messages` 负责清洗（合并连续同角色、补占位）。
- **流式必须靠请求体里的 `"stream": true`**，不是 `Accept` 头。只设 `Accept` 时上游会返回整段 JSON，
  我们的 SSE 解析器读不到任何事件——表现为"空回答 + 0 token"，这是踩过的坑。

## 2. 响应

非流式：取 `content[].type == "text"` 拼接；`usage` 四项都要读（含 `cache_read_input_tokens` / `cache_creation_input_tokens`）。

流式（SSE）事件序列：

```
message_start           -> 记录 model / usage.input_tokens
content_block_start     -> thinking 块初始文本
content_block_delta     -> text_delta 拼接正文；thinking_delta 拼接思考
message_delta           -> stop_reason + usage.output_tokens
message_stop
error                   -> 抛 TransientError
```

## 3. 能力探测（关键）

`transport.probe()` 用一次 `GET {base}{models_path}` 判断"这到底是不是 API"，**不花 token**：

| 结果 | 判定 | 含义 |
|---|---|---|
| `content-type` 含 json，或 body 以 `{` 开头 | `json_api` ✅ | 是兼容服务（401 也算，说明路径对） |
| `content-type` 含 html，或 body 以 `<!doctype html` 开头 | `web_spa` ❌ | 这是个网页应用，不是 API |
| 其它状态码 | `http_405` 等 ❌ | 路径不对或被 nginx 拦了 |
| DNS 失败 | `dns` ❌ | 域名解析不了 |
| TLS 校验失败 | `tls_verify` ❌ | 自签证书，需 `verify_tls=false` |
| 连接被拒/超时 | `connect` ❌ | 端口不通，考虑隧道 |

`transport.mode = "auto"` 时：直连 probe 失败 → 自动 `tunnel.start()` → 对 `127.0.0.1:<local_port>` 再 probe 一次。

**为什么需要这个**：企业网关常见形态是"同一个域名，nginx 对外是门户/商城，API 在另一个 vhost 或只在内网"。只看端口通不通会误判。

## 4. 错误映射

| HTTP | 异常 | 处理 |
|---|---|---|
| 401 / 403 | `AuthError` | 不重试，退出码 4，提示换 key |
| 429 / 529 | `RateLimited` | 退避重试，优先用响应里的 `retry_after` |
| 5xx | `TransientError` | 指数退避，最多 `max_retries` |
| 404 / 400 且提到 model | `ModelUnavailable` | 走 `fallback_chain` 下一个别名 |
| 返回 HTML | `EndpointError` | 立即失败并说明"这不是 API" |

退出码：`0` 成功、`1` 一般失败、`2` 配置错、`3` 端点不可用、`4` 认证失败、`130` 中断。

## 5. CLI 后端（可选）

`backend.kind = "cli"` 时，把网关地址注入环境变量再驱动本机 `claude`：

```
ANTHROPIC_BASE_URL=<resolved base>
ANTHROPIC_AUTH_TOKEN=<key>
ANTHROPIC_MODEL=<alias>
ANTHROPIC_SMALL_FAST_MODEL=<fast 档 alias>
```

参数映射：

| 本 skill 概念 | CLI 参数 |
|---|---|
| 模型 | `--model <alias>` |
| 思考等级 | `--effort low|medium|high|xhigh|max` |
| 自动压缩 | `--autocompact auto`（或 `100k`） |
| 续接会话 | `--resume <session_id>`，需要分支时加 `--fork-session` |
| 系统提示 | `--append-system-prompt` |
| 只读模式 | `--disallowedTools Bash Edit Write …` |
| 输出 | `--output-format stream-json --verbose --include-partial-messages` |

从 `stream-json` 里读三样东西：`system/init` 的 `session_id`、`stream_event` 的 `text_delta`、`result` 的 `usage`/`total_cost_usd`/`is_error`。

如果 `--resume` 报会话不存在（例如状态目录被清），自动丢弃 `cli_session_id` 再用折叠后的历史重跑一次。

> 状态：CLI 路径已实现但未在本次环境验证通过（本机 `claude` 调用被环境终止，无输出）。企业用户默认走 `http`，不依赖它。

## 6. 计费估算

```python
cost = (in*price_in + out*price_out
        + cache_read*price_in*0.1
        + cache_creation*price_in*1.25) / 1e6
```

价格来自 `models.registry.<alias>.input_cost / output_cost`（美元/百万 token）。仅为提示量级，以网关账单为准。
