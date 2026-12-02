@echo off
:: MyFintech Backup Launcher
:: Called by Windows Task Scheduler - runs backup.sh via Git Bash (database on the Linux box -> \\HomeNAS\Finance\Finance)

set LOGDIR=%LOCALAPPDATA%\MyFintech
set LOG=%LOGDIR%\backup.log
set BASH="C:\Program Files\Git\usr\bin\bash.exe"
set SCRIPT=C:/Github/MyFinTech/Myfintech/scripts/backup.sh

if not exist "%LOGDIR%" mkdir "%LOGDIR%"
echo. >> "%LOG%"
echo [%DATE% %TIME%] Starting backup >> "%LOG%"

%BASH% "%SCRIPT%" >> "%LOG%" 2>&1
set RC=%ERRORLEVEL%

if %RC% EQU 0 (
    echo [%DATE% %TIME%] Backup succeeded >> "%LOG%"
) else (
    echo [%DATE% %TIME%] Backup FAILED (exit code %RC%^) >> "%LOG%"
)
exit /b %RC%
