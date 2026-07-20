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
set "STOCKDB_SERVICE_TASK=QHunter StockDB Service"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not defined STOCKDB_HOST set "STOCKDB_HOST=127.0.0.1"
if not defined STOCKDB_PORT set "STOCKDB_PORT=7899"

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

if /i "%~1"=="--stockdb-update" goto stockdb_update
if /i "%~1"=="--stockdb-service" goto stockdb_service
if /i "%~1"=="--install-stockdb-tasks" goto install_stockdb_tasks

cd /d "%ROOT%"

call :log startup begin
call :ensure_stockdb_update_task
call :ensure_stockdb_service_task

call :log start Goldminer3
start "goldminer3" "%GOLDMINER%"

call :log wait gm terminal service 127.0.0.1:7001
call :wait_port 127.0.0.1 7001 90
if errorlevel 1 (
  call :log WARN gm terminal service 7001 not ready after 90s
)

call :start_stockdb_service
if errorlevel 1 (
  call :log WARN StockDB service not ready after startup
)

timeout /t 5 /nobreak > nul

call :log start gm_api_agent
start "gm_api_agent" /min cmd /c "uv --project .\gmtrade_bridge run python -m gmtrade_bridge.gm_api_agent >> .\gmtrade_bridge\logs\gm_api_agent.log 2>&1"

timeout /t 12 /nobreak > nul

call :log start gmtrade_bridge uvicorn
start "gmtrade_bridge" /min cmd /c "uv --project .\gmtrade_bridge run python -m uvicorn gmtrade_bridge.main:app --host 0.0.0.0 --port 4400 >> .\gmtrade_bridge\logs\gmtrade_bridge.log 2>&1"

call :log startup commands submitted
exit /b 0

:install_stockdb_tasks
cd /d "%ROOT%"
call :log StockDB task installation begin
call :ensure_stockdb_update_task
if errorlevel 1 exit /b 1
call :ensure_stockdb_service_task
if errorlevel 1 exit /b 1
call :log StockDB task installation completed
exit /b 0

:stockdb_service
cd /d "%STOCKDB_DIR%"
call :log StockDB service task process begin
if not exist "%STOCKDB_EXE%" (
  call :log ERROR stockdb.exe not found in %STOCKDB_DIR%
  exit /b 1
)
"%STOCKDB_EXE%" >> "%LOG_DIR%\stockdb.log" 2>&1
set "STOCKDB_EC=!errorlevel!"
call :log StockDB service task process exit_code=!STOCKDB_EC!
exit /b !STOCKDB_EC!

:stockdb_update
cd /d "%ROOT%"
call :log StockDB daily update begin
call :ensure_stockdb_service_task
if errorlevel 1 (
  call :log ERROR StockDB service task unavailable; abort daily update
  exit /b 5
)

taskkill /f /im stockdb.exe > nul 2>&1
timeout /t 2 /nobreak > nul

set "UPDATE_EC=0"
if not exist "%STOCKDB_UPDATER%" (
  call :log ERROR StockDB updater not found: %STOCKDB_UPDATER%
  set "UPDATE_EC=2"
) else (
  call :run_stockdb_updater
  call :log StockDB updater exit_code=!UPDATE_EC!
)

call :start_stockdb_service
if errorlevel 1 (
  call :log ERROR StockDB service not ready after daily update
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
schtasks /create /tn "%STOCKDB_UPDATE_TASK%" /tr "%TASK_COMMAND%" /sc daily /st 05:00 /rl highest /f > nul 2>&1
if errorlevel 1 (
  call :log WARN unable to register daily StockDB update task
  exit /b 1
)
call :log daily StockDB update task registered at 05:00
exit /b 0

:ensure_stockdb_service_task
set "TASK_SCRIPT=%BRIDGE_DIR%\scripts\start_gm_api_bridge.bat"
if not exist "%TASK_SCRIPT%" (
  call :log WARN canonical startup script not found: %TASK_SCRIPT%
  exit /b 1
)
schtasks /query /tn "%STOCKDB_SERVICE_TASK%" > nul 2>&1
if not errorlevel 1 (
  call :log StockDB service task already registered
  exit /b 0
)
set "TASK_COMMAND=%ComSpec% /d /c %TASK_SCRIPT% --stockdb-service"
schtasks /create /tn "%STOCKDB_SERVICE_TASK%" /tr "%TASK_COMMAND%" /sc onlogon /rl highest /f > nul 2>&1
if errorlevel 1 (
  call :log WARN unable to register StockDB service task
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; Set-ScheduledTask -TaskName '%STOCKDB_SERVICE_TASK%' -Settings $settings | Out-Null"
if errorlevel 1 (
  call :log WARN unable to configure StockDB service task lifetime
  schtasks /delete /tn "%STOCKDB_SERVICE_TASK%" /f > nul 2>&1
  exit /b 1
)
call :log StockDB service task registered at logon with unlimited lifetime
exit /b 0

:run_stockdb_updater
set "UPDATE_EC=0"
if not exist "%STOCKDB_UPDATER%" (
  call :log ERROR StockDB updater not found: %STOCKDB_UPDATER%
  set "UPDATE_EC=2"
  exit /b 0
)
call :log launch StockDB updater in background, auto-stop after data dir idle
powershell -NoProfile -ExecutionPolicy Bypass -Command "$proc = Start-Process -FilePath '%STOCKDB_UPDATER%' -WorkingDirectory '%STOCKDB_DIR%' -PassThru; $dataDir = Join-Path '%STOCKDB_DIR%' 'data'; $f0 = Get-ChildItem -Path $dataDir -Recurse -ErrorAction SilentlyContinue; $baseline = $null; if ($f0) { $baseline = ($f0 | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime }; $prev = $baseline; $idle = 0; $idleLimit = 8; $elapsed = 0; $maxWait = 7200; $stoppedForIdle = $false; while (-not $proc.HasExited -and $elapsed -lt $maxWait) { Start-Sleep -Seconds 15; $elapsed += 15; $files = Get-ChildItem -Path $dataDir -Recurse -ErrorAction SilentlyContinue; if (-not $files) { continue }; $cur = ($files | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime; $started = ($baseline -eq $null) -or ($cur -gt $baseline); if ($started) { if ($cur -eq $prev) { $idle++ } else { $idle = 0; $prev = $cur }; if ($idle -ge $idleLimit) { $stoppedForIdle = $true; Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue; $proc.WaitForExit(); break } } }; if ($stoppedForIdle) { exit 0 }; if ($proc.HasExited) { exit $proc.ExitCode }; Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue; $proc.WaitForExit(); exit 4"
set "UPDATE_EC=!errorlevel!"
exit /b 0

:start_stockdb_service
call :log start StockDB through service task
if not exist "%STOCKDB_EXE%" (
  call :log ERROR stockdb.exe not found in %STOCKDB_DIR%
  exit /b 1
)
if not exist "%STOCKDB_DIR%\stockdb.conf" (
  call :log WARN stockdb.conf not found in %STOCKDB_DIR%
)
schtasks /run /tn "%STOCKDB_SERVICE_TASK%" > nul 2>&1
if errorlevel 1 (
  call :log WARN unable to submit StockDB service task
)
call :wait_port %STOCKDB_HOST% %STOCKDB_PORT% 60
if errorlevel 1 exit /b 1
call :wait_stockdb_query %STOCKDB_HOST% %STOCKDB_PORT% 60
if errorlevel 1 (
  call :log WARN StockDB port is open but daily query validation failed
  exit /b 1
)
call :log StockDB service ready
exit /b 0

:wait_stockdb_query
set "HOST=%~1"
set "PORT=%~2"
set "WAIT_SECONDS=%~3"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$deadline=(Get-Date).AddSeconds(%WAIT_SECONDS%); $endDate=Get-Date -Format yyyyMMdd; $startDate=(Get-Date).AddDays(-14).ToString('yyyyMMdd'); $table=[uri]::EscapeDataString(([string][char]0x65E5) + 'k'); $key1=[uri]::EscapeDataString('key:600633'); $key2=[uri]::EscapeDataString('fwd:' + $startDate + ',' + $endDate); $url='http://%HOST%:%PORT%/?cmd=vals&t=' + $table + '&k1=' + $key1 + '&k2=' + $key2; while((Get-Date) -lt $deadline){ try { $response=Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 5 -ErrorAction Stop; ConvertFrom-Json -InputObject $response.Content -ErrorAction Stop | Out-Null; exit 0 } catch {}; Start-Sleep -Seconds 2 }; exit 1"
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
