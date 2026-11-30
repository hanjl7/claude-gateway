#Requires -Version 5.1
<#
  Claude 模型技能 —— Windows 安装脚本

  用法（PowerShell）：
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.ps1))) -Key cgw_live_xxx

  或者下载后运行：
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Key cgw_live_xxx

  不带 -Key 也可以先装，之后再 `cg bind`。
#>
[CmdletBinding()]
param(
    [string]$Key = "",
    [string]$Dest = ""
)

$ErrorActionPreference = "Stop"
$Repo   = "hanjl7/claude-gateway"
$Branch = "main"

if (-not $Dest) {
    $Dest = if ($env:CLAUDE_GATEWAY_SKILL_DIR) {
        $env:CLAUDE_GATEWAY_SKILL_DIR
    } else {
        Join-Path $HOME ".workbuddy\skills\claude-gateway"
    }
}

function Say($msg) { Write-Host $msg }
function Fail($msg) { Write-Host "X $msg" -ForegroundColor Red; exit 1 }

# ---------------------------------------------------------------- python
function Find-Python {
    $cands = New-Object System.Collections.Generic.List[string]

    # WorkBuddy 自带解释器优先
    $base = Join-Path $HOME ".workbuddy\binaries\python"
    if (Test-Path $base) {
        $vers = Join-Path $base "versions"
        if (Test-Path $vers) {
            Get-ChildItem $vers -Directory -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object { $cands.Add((Join-Path $_.FullName "python.exe")) }
        }
        $cands.Add((Join-Path $base "current\python.exe"))
    }

    foreach ($name in @("py", "python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $cands.Add($cmd.Source) }
    }

    foreach ($c in $cands) {
        if (-not (Test-Path $c)) { continue }
        $prefix = @()
        if ((Split-Path $c -Leaf).ToLower() -in @("py", "py.exe")) { $prefix = @("-3") }
        try {
            $out = & $c @prefix -c "import sys;print(sys.version_info[0]*100+sys.version_info[1])" 2>$null
            if ($out -and [int]$out -ge 311) { return @{ Exe = $c; Prefix = $prefix } }
        } catch { }
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Fail "找不到 Python 3.11+。装个 WorkBuddy 就有了（自带 3.13），或从 python.org 装 3.12+。"
}
Say ("-> 使用 Python: " + $py.Exe)

# ---------------------------------------------------------------- 代码
Say "-> 安装到 $Dest"
New-Item -ItemType Directory -Force -Path (Split-Path $Dest -Parent) | Out-Null

$git = Get-Command git -ErrorAction SilentlyContinue
if ($git) {
    if (Test-Path (Join-Path $Dest ".git")) {
        Say "-> 已存在，更新中"
        & git -C $Dest fetch --quiet origin $Branch
        & git -C $Dest reset --hard --quiet "origin/$Branch"
    } else {
        if (Test-Path $Dest) { Remove-Item $Dest -Recurse -Force }
        & git clone --quiet --depth 1 --branch $Branch "https://github.com/$Repo.git" $Dest
    }
} else {
    Say "-> 没有 git，下载压缩包"
    $tmp = Join-Path $env:TEMP ("cg-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    $zip = Join-Path $tmp "repo.zip"
    Invoke-WebRequest -UseBasicParsing "https://github.com/$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $tmp -Force
    $inner = Get-ChildItem $tmp -Directory | Where-Object { $_.Name -like "claude-gateway-*" } | Select-Object -First 1
    if (-not $inner) { Fail "压缩包结构异常" }
    if (Test-Path $Dest) { Remove-Item $Dest -Recurse -Force }
    Move-Item $inner.FullName $Dest
    Remove-Item $tmp -Recurse -Force
}

$cg = Join-Path $Dest "scripts\cg.py"
$prefix = $py.Prefix          # 可能是空数组；用 @prefix 展开，不要用 @($py.Prefix)

# ---------------------------------------------------------------- Key
if ($Key) {
    Say "-> 绑定访问 Key"
    & $py.Exe @prefix $cg bind $Key
    if ($LASTEXITCODE -ne 0) { Fail "Key 绑定失败，见上面的提示" }
    # setx 只影响新进程，本窗口自检要显式设置
    $env:CLAUDE_GATEWAY_KEY = $Key
} else {
    & $py.Exe @prefix $cg env *> $null
    if ($LASTEXITCODE -ne 0) {
        Say ""
        Say "! 还没有绑定 Key：向管理员要一个 cgw_live_...，然后执行"
        Say ("    & `"$($py.Exe)`" `"$cg`" bind cgw_live_xxx")
    }
}

# ---------------------------------------------------------------- 自检
Say "-> 自检"
& $py.Exe @prefix $cg doctor
if ($LASTEXITCODE -ne 0) {
    Say ""
    Say "安装完成，但自检未通过 —— 先看上面的提示，或运行："
    Say ("  & `"$($py.Exe)`" `"$cg`" doctor")
    exit 1
}

Say ""
Say "装好了。在 WorkBuddy 里直接说：用 Claude 帮我……"
Say "（Key 已写入用户环境变量，重开终端或重启 WorkBuddy 后生效）"
