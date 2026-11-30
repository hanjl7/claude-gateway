@echo off
REM Claude 模型技能 —— Windows 一键安装（双击或 cmd 里运行）
REM 用法: install.cmd cgw_live_xxx
setlocal
set "KEY=%~1"
if "%KEY%"=="" (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.ps1)))"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/hanjl7/claude-gateway/main/install.ps1))) -Key '%KEY%'"
)
echo.
pause
