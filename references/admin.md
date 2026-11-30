# 管理员手册（员工不用看）

## 架构

```
员工电脑（只有 WorkBuddy）                     公司服务器 104.233.200.184
┌──────────────────────────┐          TLS      ┌──────────────────────────────┐
│ cg.py  ── x-gw-key ───> │ ───────────────>  │ nginx :7771                  │
│ 固定证书校验 assets/gw.crt │                   │  cgw_live_* → 映射出上游 Key  │
└──────────────────────────┘                   │  → https://api.anthropic.com │
                                               └──────────────────────────────┘
```

要点：

- 员工拿到的是**公司自建 Key**（`cgw_live_*`），不是 Anthropic 的 Key。
- 服务器上一张 `map` 表把自建 Key 换成上游 Key；**上游 Key 永不出机器**。
- 自建 Key 可以按人、按部门发，吊销只影响那一把。
- **不走 SSH、不走代理设置**，员工端零配置。
- TLS 用自签证书 + 客户端固定证书（pinned CA），租户不明白 PKI 也能安全。

## 服务器现状

| 项 | 值 |
| --- | --- |
| 主机 | `proya-mail-ops@104.233.200.184:52047`（proya-qa-1，Debian 13） |
| nginx | 1.26.3，配置 `/etc/nginx/conf.d/claude-proxy.conf`（mode 600） |
| 监听 | `0.0.0.0:7771 ssl` |
| 证书 | `/etc/nginx/claude-gw/gw.crt` + `gw.key`（10 年，SAN=IP:104.233.200.184） |
| 上游 | `https://api.anthropic.com` |
| 限流 | 每 IP 8 r/s（burst 20）+ 并发 8 |

配置全文（密钥与令牌已用占位符替代）：

```nginx
limit_req_zone  $binary_remote_addr zone=claudegw:10m rate=8r/s;
limit_conn_zone $binary_remote_addr zone=claudeconn:10m;

server {
    listen 0.0.0.0:7771 ssl;
    server_name _;
    ssl_certificate     /etc/nginx/claude-gw/gw.crt;
    ssl_certificate_key /etc/nginx/claude-gw/gw.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 64m;
    server_tokens off;

    location / {
        if ($http_x_gw_token != "<EMPLOYEE_TOKEN>") { return 403; }
        limit_req  zone=claudegw burst=20 nodelay;
        limit_conn claudeconn 8;

        proxy_pass https://api.anthropic.com;
        proxy_http_version 1.1;
        proxy_ssl_server_name on;
        proxy_ssl_name api.anthropic.com;
        proxy_set_header Host api.anthropic.com;

        proxy_set_header x-api-key "<REAL_ANTHROPIC_KEY>";
        proxy_set_header x-gw-token "";
        proxy_set_header X-Real-IP "";
        proxy_set_header X-Forwarded-For "";
        proxy_set_header X-Forwarded-Proto "";

        proxy_buffering off;
        proxy_cache off;
        proxy_request_buffering off;
        chunked_transfer_encoding on;
        proxy_set_header Connection "";
        proxy_connect_timeout 20s;
        proxy_send_timeout 900s;
        proxy_read_timeout 900s;
    }
}
```

同时已 `rm /etc/nginx/sites-enabled/default`——该机 80/443 被业务占用，默认站点会抢端口导致 nginx 起不来。
重载用全路径：`sudo /usr/sbin/nginx -t && sudo systemctl reload nginx`。

## 自建 Key 管理

密钥映射表：`/etc/nginx/conf.d/claude-keys.conf`（600，含上游 Key）

```nginx
map_hash_bucket_size 256;   # Key 较长，必须加大，否则 nginx 起不来
map_hash_max_size 4096;

map $http_x_gw_key $gw_label {          # 只用于日志，统计谁的用量
    default     "";
    "cgw_live_xxx"  "staff-all";
    "cgw_live_yyy"  "ops-admin";
}

map $http_x_gw_key $gw_upstream_key {   # 换成真实上游 Key
    default     "";
    "cgw_live_xxx"  "sk-ant-...";
    "cgw_live_yyy"  "sk-ant-...";
}
```

**发一把新 Key**（给某个部门或某个人）：

```bash
python3 -c "import secrets;print('cgw_live_'+secrets.token_hex(20))"
# 在两个 map 里各加一行（label 写人名/部门名），nginx -t && systemctl reload nginx
```

**吊销**：删掉那两行，reload 立即生效，其他人不受影响。

**看用量**：

```bash
sudo tail -f /var/log/nginx/claude-gw.log
# 179.255.143.98 [...] key=staff-all "POST /v1/messages" 200 6357 rt=2.625
```

日志只记 label，不记 Key 本身——可以放心留着做审计。

员工端换 Key 不用重装：`cg set-key cgw_live_新值`。

> 注意：Key 随安装包分发，拿到包的人都能用。要真正按人隔离，就一部门一把、离职即删，
> 或把 `$gw_label` 接到公司 SSO/网关鉴权上。

## 安全边界（必须知道）

- 端口开放后，**全网都能连**，安全性完全依赖那枚令牌。不要把它贴到群里或提交到公开仓库。
- 想收紧：`listen` 前加 IP 白名单，或改用公司 VPN 段。
- 服务器的 `/etc/nginx/conf.d/claude-proxy.conf` 里有真实 Key，务必保持 600 且不要提交到 git。
- nginx access log 不含请求头，不会泄露令牌；但也不要开启 `$http_*` 变量日志。

## 故障对照

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 员工端 `401` | 自建 Key 不在映射表里 | 加一行 map，或 `cg set-key` 换新值 |
| 员工端 `connect` 超时 | 7771 被防火墙拦 | 让 IT 放行出站 7771，或改端口 |
| nginx 起不来：`map_hash_bucket_size` | Key 太长，桶不够 | 文件头加 `map_hash_bucket_size 256;` |
| 502 | 服务器到 Anthropic 不通 | 机上 `curl -I https://api.anthropic.com` |
| 流式卡住不动 | `proxy_buffering` 开了 | 关掉并 reload |
| `model: fable` 404 | 客户端发了别名 | 配置 `models.send = "id"` |
| `thinking.type.enabled` 400 | 新模型要 adaptive | 已在代码里自动协商，确认版本为 v2 |

## 重建（换机器）

```bash
sudo apt-get install -y nginx-light
sudo mkdir -p /etc/nginx/claude-gw && cd /etc/nginx/claude-gw
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout gw.key -out gw.crt -subj "/CN=claude-gw" \
  -addext "subjectAltName=IP:<公网IP>"
sudo chmod 600 gw.key
# 写入上面那份 conf，chmod 600，nginx -t && reload
rm -f /etc/nginx/sites-enabled/default
```

证书换新时，**必须同步替换 skill 里的 `assets/gw.crt`**，否则客户端固定校验会直接拒绝连接（这是特性，不是 bug）。
