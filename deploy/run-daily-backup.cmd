@echo off
setlocal
set "APP=C:\Apps\AvemelTaskTracker"
set "PYTHON=%APP%\.venv\Scripts\python.exe"
set "CONFIG=%APP%\config.yaml"
set "LOG=%APP%\data\backups\backup-task.log"

cd /d "%APP%" || exit /b 10
echo [%DATE% %TIME%] Starting verified SQLite backup.>>"%LOG%"
"%PYTHON%" -m mailtracker --config "%CONFIG%" backup >>"%LOG%" 2>&1
set "RESULT=%ERRORLEVEL%"
echo [%DATE% %TIME%] Backup task exit code %RESULT%.>>"%LOG%"
exit /b %RESULT%
