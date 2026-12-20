@echo off
setlocal
cd /d "%~dp0.."
set "EXE=%~dp0target\release\pvp-desktop.exe"

rem Rebuild only when the exe is missing or older than shell sources;
rem this prevents launching a stale binary after editing the desktop shell.
set "NEED="
if not exist "%EXE%" set "NEED=1"
for %%E in ("%EXE%") do set "TEXE=%%~tE"
if not defined NEED (
  for %%F in ("%~dp0src\*.rs" "%~dp0src\*.html" "%~dp0src\*.js" "%~dp0Cargo.toml" "%~dp0Cargo.lock" "%~dp0build.rs") do (
    if exist "%%F" if "%TEXE%" LSS "%%~tF" set "NEED=1"
  )
)
if defined NEED (
  where cargo >nul 2>nul
  if not errorlevel 1 cargo build --release --manifest-path "%~dp0Cargo.toml"
)

if not exist "%EXE%" set "EXE=%~dp0target\debug\pvp-desktop.exe"
if not exist "%EXE%" goto noexe
start "" "%EXE%"
exit /b 0
:noexe
echo desktop shell exe not found: desktop\target\release\pvp-desktop.exe
echo Run "cargo build --release" in desktop\ first.
echo.
pause
exit /b 1