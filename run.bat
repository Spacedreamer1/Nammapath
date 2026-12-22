@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title ISRI Live Map Dashboard Launcher

echo ============================================================
echo   ISRI Live Map Dashboard - Bengaluru (Port 8001)
echo ============================================================
echo.

REM Optional station watch/discovery overrides (preserved if set in .env)
set "ISRI_WATCH="
set "ISRI_DISCOVER="
set "RAILRADAR_API_KEY="
set "ORS_API_KEY="
set "TOMTOM_API_KEY="
set "GEMINI_API_KEY="

REM Load previously saved keys from .env (if present) without modifying them
if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%~A"=="" set "%%~A=%%B"
    )
)

:ChooseMode
echo Select startup mode:
echo   [1] Mock Mode  (offline / simulated trains, no API keys needed)
echo   [2] Real Mode  (live RailRadar trains, ORS routing, TomTom traffic)
echo.
set "_mode_choice="
set /p "_mode_choice=Enter 1 or 2: "

if "%_mode_choice%"=="1" goto :MockMode
if "%_mode_choice%"=="2" goto :RealMode
echo Invalid choice. Please enter 1 or 2.
echo.
goto :ChooseMode

:MockMode
echo.
echo [Mock Mode] Setting ISRI_MODE=mock and clearing API keys for this session...
echo (Your saved .env file, if any, will NOT be deleted or modified.)
set "ISRI_MODE=mock"
set "ISRI_LIVE=mock"
set "RAILRADAR_API_KEY="
set "ORS_API_KEY="
set "TOMTOM_API_KEY="
set "GEMINI_API_KEY="
goto :LaunchServer

:RealMode
echo.
echo [Real Mode] Configure API keys (press ENTER to keep any saved value, or type CLEAR to remove):
echo.
call :PromptKey RAILRADAR_API_KEY "RailRadar API Key (live Indian Railways data)"
call :PromptKey ORS_API_KEY       "OpenRouteService API Key (in-graph avoid_polygons)"
call :PromptKey TOMTOM_API_KEY    "TomTom API Key (live traffic tiles & segment speeds)"
call :PromptKey GEMINI_API_KEY    "Gemini API Key (optional Google Maps Grounding)"

set "ISRI_MODE=real"
if defined RAILRADAR_API_KEY (
    set "ISRI_LIVE=railradar"
) else (
    set "ISRI_LIVE=mock"
    echo.
    echo [Note] RAILRADAR_API_KEY is empty -> train feed will use mock trains on real OSM track while routing/traffic keys stay active.
)

REM Persist entered keys cleanly to .env in this folder for future runs
(
    echo # ISRI Live Map Dashboard - Saved Real Mode API Keys
    echo RAILRADAR_API_KEY=!RAILRADAR_API_KEY!
    echo ORS_API_KEY=!ORS_API_KEY!
    echo TOMTOM_API_KEY=!TOMTOM_API_KEY!
    echo GEMINI_API_KEY=!GEMINI_API_KEY!
    if defined ISRI_WATCH echo ISRI_WATCH=!ISRI_WATCH!
    if defined ISRI_DISCOVER echo ISRI_DISCOVER=!ISRI_DISCOVER!
) > ".env"
if exist ".env" (
    echo.
    echo Saved keys to "%~dp0.env".
)
goto :LaunchServer

:PromptKey
set "_var=%~1"
set "_desc=%~2"
set "_cur=!%_var%!"
if defined _cur (
    set "_preview=****!_cur:~-4!"
    echo   %_var% - %_desc% [saved: !_preview!]
) else (
    echo   %_var% - %_desc% [not set]
)
set "_input="
set /p "_input=  > Enter %_var% (ENTER to keep): "
if defined _input (
    set "_input=!_input:"=!"
    if /i "!_input!"=="CLEAR" (
        set "%_var%="
    ) else if not "!_input!"=="" (
        set "%_var%=!_input!"
    )
)
echo.
exit /b 0

:LaunchServer
echo.
echo ============================================================
echo   Mode      : %ISRI_MODE% (ISRI_LIVE=%ISRI_LIVE%)
echo   URL       : http://127.0.0.1:8001/
echo   Press Ctrl+C in this window to stop the server.
echo ============================================================
echo.

REM Wait ~2s for Uvicorn to bind, then automatically open the dashboard in default browser
start "" /b cmd /c "ping -n 3 127.0.0.1 >nul && start http://127.0.0.1:8001/"

python -m uvicorn api:app --host 127.0.0.1 --port 8001 --reload
set "_exit_code=%ERRORLEVEL%"

echo.
if not "%_exit_code%"=="0" (
    echo [ERROR] Server exited with code %_exit_code%. Review the traceback above.
) else (
    echo ISRI server stopped cleanly.
)
pause
endlocal
