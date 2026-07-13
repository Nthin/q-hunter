@echo off
chcp 65001 > nul
setlocal EnableExtensions EnableDelayedExpansion

set "ROOT=C:\Users\Xuefe\Downloads"
set "BRIDGE_DIR=%ROOT%\gmtrade_bridge"
set "LOG_DIR=%BRIDGE_DIR%\logs"
set "STOCKDB_DIR=%ROOT%\stockdb"
set "GOLDMINER=C:\Users\Xuefe\AppData\Roaming\Hongshu Goldminer3\goldminer3.exe"
set "STOCKDB_EXE=%STOCKDB_DIR%\stockdb.exe"
set "STOCKDB_UPDATER=%STOCKDB_DIR%\数据更新.exe"
set "STOCKDB_UPDATE_TASK=QHunter StockDB Daily Update"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not defined STOCKDB_HOST set "STOCKDB_HOST=127.0.0.1"
if not defined STOCKDB_PORT set "STOCKDB_PORT=7899"

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

if /i "%~1"=="--stockdb-update" goto stockdb_update

cd /d "%ROOT%"

call :log startup begin
call :ensure_stockdb_update_task

call :log start Goldminer3
start "goldminer3" "%GOLDMINER%"

call :log wait gm terminal service 127.0.0.1:7001
call :wait_port 127.0.0.1 7001 90
if errorlevel 1 (
  call :log WARN gm terminal service 7001 not ready after 90s
)

call :start_stockdb
if errorlevel 1 (
  call :log WARN StockDB 7899 not ready after 60s
)

timeout /t 5 /nobreak > nul

call :log start gm_api_agent
start "gm_api_agent" /min cmd /c "uv --project .\gmtrade_bridge run python -m gmtrade_bridge.gm_api_agent >> .\gmtrade_bridge\logs\gm_api_agent.log 2>&1"

timeout /t 12 /nobreak > nul

call :log start gmtrade_bridge uvicorn
start "gmtrade_bridge" /min cmd /c "uv --project .\gmtrade_bridge run python -m uvicorn gmtrade_bridge.main:app --host 0.0.0.0 --port 4400 >> .\gmtrade_bridge\logs\gmtrade_bridge.log 2>&1"

call :log startup commands submitted
exit /b 0

:stockdb_update
cd /d "%ROOT%"
call :log StockDB daily update begin

taskkill /f /im stockdb.exe > nul 2>&1
timeout /t 2 /nobreak > nul

set "UPDATE_EC=0"
if not exist "%STOCKDB_UPDATER%" (
  call :log ERROR StockDB updater not found: %STOCKDB_UPDATER%
  set "UPDATE_EC=2"
) else (
  pushd "%STOCKDB_DIR%"
  start "" /wait "%STOCKDB_UPDATER%"
  set "UPDATE_EC=!errorlevel!"
  popd
  call :log StockDB updater exit_code=!UPDATE_EC!
)

call :start_stockdb
if errorlevel 1 (
  call :log ERROR StockDB 7899 not ready after daily update
  exit /b 3
)

if not "%UPDATE_EC%"=="0" (
  call :log ERROR StockDB daily update failed; service restarted
  exit /b %UPDATE_EC%
)

call :log StockDB daily update completed
exit /b 0

:ensure_stockdb_update_task
set "TASK_SCRIPT=%BRIDGE_DIR%\scripts\start_gm_api_bridge.bat"
if not exist "%TASK_SCRIPT%" (
  call :log WARN canonical startup script not found: %TASK_SCRIPT%
  exit /b 1
)
set "TASK_COMMAND=%ComSpec% /d /c %TASK_SCRIPT% --stockdb-update"
schtasks /create /tn "%STOCKDB_UPDATE_TASK%" /tr "%TASK_COMMAND%" /sc daily /st 05:00 /f > nul 2>&1
if errorlevel 1 (
  call :log WARN unable to register daily StockDB update task
  exit /b 1
)
call :log daily StockDB update task registered at 05:00
exit /b 0

:start_stockdb
call :log start StockDB from %STOCKDB_DIR%
if not exist "%STOCKDB_EXE%" (
  call :log ERROR stockdb.exe not found in %STOCKDB_DIR%
  exit /b 1
)
if not exist "%STOCKDB_DIR%\stockdb.conf" (
  call :log WARN stockdb.conf not found in %STOCKDB_DIR%
)
pushd "%STOCKDB_DIR%"
start "stockdb" /min cmd /c ""%STOCKDB_EXE%" >> "%LOG_DIR%\stockdb.log" 2>&1"
popd
call :wait_port 127.0.0.1 7899 60
exit /b %errorlevel%

:log
for /f %%T in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-ddTHH:mm:ss"') do set "TS=%%T"
echo [%TS%] %* >> "%LOG_DIR%\startup.log"
exit /b 0

:wait_port
set "HOST=%~1"
set "PORT=%~2"
set "WAIT_SECONDS=%~3"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$deadline=(Get-Date).AddSeconds(%WAIT_SECONDS%); while((Get-Date) -lt $deadline){ try { $c=New-Object Net.Sockets.TcpClient; $iar=$c.BeginConnect('%HOST%', %PORT%, $null, $null); if($iar.AsyncWaitHandle.WaitOne(1000)){ $c.EndConnect($iar); $c.Close(); exit 0 }; $c.Close() } catch {}; Start-Sleep -Seconds 1 }; exit 1"

exit /b %errorlevel%
