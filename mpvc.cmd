@echo off
rem Windows launcher. Usage: mpvc.cmd video^|music^|manga [mpv args...]
rem Group names come from configs\mpv-<group>.toml.
setlocal

if not defined USERHOME set "USERHOME=%USERPROFILE%"
if defined MPV_DATA_ROOT (set "DATA_ROOT=%MPV_DATA_ROOT%") else (set "DATA_ROOT=%USERHOME%\Local\Data")

if "%~1"=="" (
    echo Usage: mpvc.cmd ^<group^> [mpv args...]
    exit /b 1
)

set "GROUP=%~1"
set "CONFIG_DIR=%DATA_ROOT%\mpvc_%GROUP%"
if not exist "%CONFIG_DIR%\" (
    echo Invalid config: %GROUP% ^(%CONFIG_DIR% not found; run just sync^)
    exit /b 1
)

rem %* ignores SHIFT in cmd.exe, so rebuild the remaining args.
set "ARGS="
:collect
shift
if "%~1"=="" goto run
set ARGS=%ARGS% "%~1"
goto collect

:run
rem cmd's PATHEXT search is immune to the bare-name match that breaks bash.
start "" mpv.exe --idle --config-dir="%CONFIG_DIR%" --force-window --keep-open=yes %ARGS%
exit /b 0
