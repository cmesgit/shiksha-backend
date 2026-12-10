@echo off
rem Shiksha Companion, pilot build (unsigned). Keep this window open while you
rem want your computer to be able to share its screen in a Shiksha class.
rem
rem   trust-key.txt  (optional, next to this file) the Shiksha server's control
rem                  key. Without it this computer can share its screen but will
rem                  not accept remote control.
rem   api-base.txt   (optional) a different server, for testing only.
rem
rem Any extra arguments are passed on, e.g. "Pair this computer.cmd" adds --pair.
setlocal
set "HERE=%~dp0"
set "API=https://api.shikshacom.com/api/sessions/collaboration/v1"
if exist "%HERE%api-base.txt" set /p API=<"%HERE%api-base.txt"
set "KEY="
if exist "%HERE%trust-key.txt" set /p KEY=<"%HERE%trust-key.txt"
if defined KEY (
  "%HERE%shiksha-companion.exe" --api-base "%API%" --trust-key "%KEY%" %*
) else (
  "%HERE%shiksha-companion.exe" --api-base "%API%" %*
)
echo.
echo Shiksha Companion has stopped. You can close this window.
pause
