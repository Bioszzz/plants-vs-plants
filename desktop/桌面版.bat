@echo off
setlocal
cd /d "%~dp0.."
set "EXE=%~dp0target\release\pvp-desktop.exe"
if not exist "%EXE%" set "EXE=%~dp0target\debug\pvp-desktop.exe"
if not exist "%EXE%" goto noexe
start "" "%EXE%"
exit /b 0
:noexe
echo 还没构建桌面壳（desktop\target\release\pvp-desktop.exe 不存在）。
echo 先在 desktop 目录执行：cargo build --release
echo.
pause
exit /b 1
