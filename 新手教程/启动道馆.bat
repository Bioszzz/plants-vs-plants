@echo off
chcp 936 >nul
title 植物斗争 · 电系道馆 Demo
cd /d "%~dp0"
where python >nul 2>nul
if not errorlevel 1 (
  python start_demo.py %*
  goto :done
)
where py >nul 2>nul
if not errorlevel 1 (
  py -3 start_demo.py %*
  goto :done
)
echo 没找到 Python。请先安装 Python 3.9 或更高版本，安装时勾选 Add Python to PATH。
pause
exit /b 1
:done
if errorlevel 1 (
  echo.
  echo 启动失败，请查看上面的报错信息。
  pause
)
