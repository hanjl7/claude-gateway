#!/usr/bin/env bash
# 一条命令安装 Claude 模型技能（WorkBuddy）
#
#   bash install.sh cgw_live_你的key
#
# 不给 key 也可以先装，之后再 `cg set-key`。
# 不依赖 git：没有 git 时自动下 tarball。

set -euo pipefail

REPO_SLUG="hanjl7/claude-gateway"
BRANCH="main"
DEST="${CLAUDE_GATEWAY_SKILL_DIR:-$HOME/.workbuddy/skills/claude-gateway}"
KEY="${1:-}"

say() { printf '%s\n' "$*"; }
die() { printf '✗ %s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || die "找不到 python3。WorkBuddy 自带 python，请确认命令在 WorkBuddy 终端里执行。"

say "→ 安装到 $DEST"
mkdir -p "$(dirname "$DEST")"

if command -v git >/dev/null 2>&1; then
  if [ -d "$DEST/.git" ]; then
    say "→ 已存在，更新中"
    git -C "$DEST" fetch --quiet origin "$BRANCH"
    git -C "$DEST" reset --hard --quiet "origin/$BRANCH"
  else
    rm -rf "$DEST"
    git clone --quiet --depth 1 --branch "$BRANCH" \
      "https://github.com/${REPO_SLUG}.git" "$DEST"
  fi
else
  say "→ 没有 git，改用压缩包"
  tmp="$(mktemp -d)"
  curl -fsSL "https://github.com/${REPO_SLUG}/archive/refs/heads/${BRANCH}.tar.gz" \
    | tar -xz -C "$tmp"
  rm -rf "$DEST"
  mv "$tmp"/* "$DEST"
  rm -rf "$tmp"
fi

if [ -n "$KEY" ]; then
  printf '%s' "$KEY" > "$DEST/assets/gateway.key"
  chmod 600 "$DEST/assets/gateway.key"
  say "→ 已写入访问 Key"
elif [ ! -s "$DEST/assets/gateway.key" ]; then
  say "! 还没有访问 Key：向管理员要一个 cgw_live_...，然后执行"
  say "    python3 $DEST/scripts/cg.py set-key cgw_live_xxx"
fi

say "→ 自检"
python3 "$DEST/scripts/cg.py" doctor || {
  say ""
  say "安装完成，但自检未通过 —— 先看上面的提示，或运行："
  say "  python3 $DEST/scripts/cg.py doctor"
  exit 1
}

say ""
say "装好了。在 WorkBuddy 里直接说：用 Claude 帮我……"
