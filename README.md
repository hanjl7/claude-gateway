# Claude 模型（WorkBuddy Skill）

在 WorkBuddy 里直接使用 Claude 模型 —— **不需要 API Key、不需要代理、不需要装 Claude Code、不需要碰命令行**。

装好之后，在对话框里说一句"用 Claude 帮我……"就行。

## 安装

### 一条命令（推荐）

**macOS / Linux** —— 打开「终端」，把 `cgw_live_xxx` 换成管理员给你的 Key：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.sh) cgw_live_xxx
```

**Windows** —— 打开 PowerShell（开始菜单搜 PowerShell），同一条思路：

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.ps1))) -Key cgw_live_xxx
```

不想碰命令行的 Windows 用户：把 `install.cmd` 和 Key 一起给他，双击运行、把 Key 填在第一行参数里即可。

两个脚本做的事一样：装到 `~/.workbuddy/skills/claude-gateway` → 写入 Key → 自检 → 打印结果。
不需要装 git（没有就自动下压缩包），不需要会命令行。

### 已经装过，想更新

```bash
# macOS / Linux
bash <(curl -fsSL https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.sh)
```

```powershell
# Windows
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.ps1)))
```

不带 Key 参数就只更新代码，不动你已有的 Key。

### 离线 / 内网

管理员直接发 zip（带 Key，走内部 IM 或文件服务器）：解压到
`~/.workbuddy/skills/claude-gateway`，或在 WorkBuddy「技能 → 安装本地技能」里选 zip。

zip 不放在这个仓库里 —— 仓库是公开的，Key 不能跟着公开。

### 没有 Key 行不行

不行。代码是公开的，**Key 既不进仓库也不进安装包**，只在首次 `bind` 时写进你的环境变量。
没绑定时 skill 会直接拒绝，并告诉你绑定命令。

```bash
python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py bind cgw_live_xxx   # 首次；先校验再写入
python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py env                 # 看当前绑的是哪一把（打码）
python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py unbind              # 解绑（之后全部拒绝）
```

绑定结果写在哪里，取决于系统：

| 系统 | 写到哪里 | 何时生效 |
| --- | --- | --- |
| macOS / Linux (zsh) | `~/.zshenv` | 重开终端 / 重启 WorkBuddy |
| macOS / Linux (bash) | `~/.bashrc` | 重开终端 / 重启 WorkBuddy |
| Windows | 用户环境变量（注册表 `HKCU\Environment`） | 新开的终端 / 重启 WorkBuddy |

想立刻在当前窗口生效：

```bash
# macOS / Linux
eval "$(python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py env --sh)"
```

```powershell
# Windows
iex (& "$env:USERPROFILE\.workbuddy\binaries\python\current\python.exe" "$env:USERPROFILE\.workbuddy\skills\claude-gateway\scripts\cg.py" env --ps)
```

## 怎么用

在 WorkBuddy 里直接说人话：

> 用 Claude 帮我评审这份合同的付款条款

WorkBuddy 会调用本 skill，自动选模型、自动控制成本，把答案整理成人话给你。你不需要知道背后用的是哪个模型。

想自己跑命令行也可以：

```bash
cd ~/.workbuddy/skills/claude-gateway
python3 scripts/cg.py ask "把这份财报提炼成三条结论" --file ./财报.txt
python3 scripts/cg.py chat          # 连续追问
```

## 它会替你做什么

| 情况 | 自动行为 |
| --- | --- |
| 翻译、润色、改格式 | 用最快的 haiku，约 1–3 秒，成本近乎为零 |
| 写报告、分析、评审 | 用 fable（默认），思考强度自动调 |
| 架构设计、复杂推理 | 升到 opus + 高强度思考 |
| 对话变长 | 上下文到 55% 自动压缩，对话不会突然失忆 |
| 某个模型不可用 | 自动换备用模型，不报错给你 |
| Anthropic 发了新版本 | 由维护者统一升级，用户无感 |

## 出问题怎么办

```bash
python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py doctor
```

| 提示 | 意思 | 怎么办 |
| --- | --- | --- |
| `未绑定 / 退出码 5` | 这台电脑还没绑过 Key | 找管理员要 `cgw_live_...`，跑 `cg.py bind <key>` |
| `401` / Key 失效 | Key 被吊销或换过 | 同上，换新 Key |
| `connect` / 超时 | 公司网络挡了 7771 | 找 IT 放行，或换网络 |
| `model ... not found` | 模型下线 | 已在 `fallback_chain` 里自动兜底，通常无需处理 |

## 模型版本

`fable / sonnet / opus / haiku` 是逻辑档位，当前**固定到具体版本**（fable → `claude-fable-5-2`）。
版本由维护者统一调整，用户不用管；要切换成"自动跟随最新"，改配置里一行即可。

```bash
python3 ~/.workbuddy/skills/claude-gateway/scripts/cg.py models   # 看当前用的是哪一版
```

## 关于 Key

包里带的是**公司自建 Key**（`cgw_live_*`），不是 Anthropic 的官方 Key：

- 自建 Key 由管理员**单独提供**，只存在你的环境变量里（`CLAUDE_GATEWAY_KEY`）
- 包里、仓库里、代码里都没有任何 Key；`python3 tests/test_flow.py` 里有一项检查专门防这个
- 它只用于访问公司网关，可以随时吊销，吊销后立刻失效
- 网关用映射表把它换成真实上游 Key，**上游 Key 永远不会下发到员工机器**
- 传输走 TLS + 固定证书校验，不是明文

## 目录结构

```
claude-gateway/
├── SKILL.md                     技能说明（WorkBuddy 读取）
├── config/default.toml          内置配置（网关地址、模型、压缩阈值）
├── assets/gw.crt                网关证书（固定校验用）
├── scripts/cg.py                命令行入口
├── scripts/{cfg,transport,llm,router,resolver,context,sessions}.py
├── install.sh / install.ps1     安装脚本（macOS·Linux / Windows）
├── references/                  配置项、路由规则、上下文方案
└── tests/                       离线测试（mock 网关，22 项）
```

跑测试：

```bash
cd ~/.workbuddy/skills/claude-gateway && python3 tests/test_flow.py
```

## 给维护者

这个仓库只放**用户装的东西**。网关部署、Key 发放与吊销、限流、审计日志、协议细节
在另一个私有仓库 `claude-gateway-ops` 里，不随这个包分发。

要做的只有两件：发 zip、发 Key。

## 许可

MIT
