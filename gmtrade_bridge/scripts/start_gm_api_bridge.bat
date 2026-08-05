@echo off
chcp 65001 > nul
setlocal EnableExtensions EnableDelayedExpansion

set "ROOT=C:\Users\Xuefe\Downloads"
set "BRIDGE_DIR=%ROOT%\gmtrade_bridge"
set "LOG_DIR=%BRIDGE_DIR%\logs"
set "STOCKDB_DIR=%ROOT%\stockdb"
set "GOLDMINER=C:\Users\Xuefe\AppData\Roaming\Hongshu Goldminer3\goldminer3.exe"
set "STOCKDB_EXE=%STOCKDB_DIR%\stockdb.exe"
set "STOCKDB_UPDATER="
rem Task names must not contain: colon star question-mark quote lt gt pipe backslash
set "STOCKDB_UPDATE_TASK_LEGACY=QHunter StockDB Daily Update"
set "STOCKDB_UPDATE_TASK_0700=QHunter StockDB Update 0700"
set "STOCKDB_UPDATE_TASK_1600=QHunter StockDB Update 1600"
set "STOCKDB_SERVICE_TASK=QHunter StockDB Service"
set "TASK_SCRIPT=%BRIDGE_DIR%\scripts\start_gm_api_bridge.bat"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not defined STOCKDB_HOST set "STOCKDB_HOST=127.0.0.1"
if not defined STOCKDB_PORT set "STOCKDB_PORT=7899"

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

if /i "%~1"=="--stockdb-update" goto stockdb_update
if /i "%~1"=="--stockdb-service" goto stockdb_service

cd /d "%ROOT%"

call :log startup begin
call :resolve_stockdb_updater
call :cleanup_stockdb_update_tasks
call :ensure_stockdb_update_tasks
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
rem Hot update only: run updater, do not kill or restart stockdb.exe
cd /d "%STOCKDB_DIR%"
call :log StockDB hot update begin
call :resolve_stockdb_updater
if not defined STOCKDB_UPDATER (
  call :log ERROR StockDB updater exe not found under %STOCKDB_DIR%
  exit /b 2
)
if not exist "!STOCKDB_UPDATER!" (
  call :log ERROR StockDB updater not found: !STOCKDB_UPDATER!
  exit /b 2
)
call :log launching StockDB updater: !STOCKDB_UPDATER!
"!STOCKDB_UPDATER!"
set "UPDATE_EC=!errorlevel!"
call :log StockDB hot update exit_code=!UPDATE_EC!
exit /b !UPDATE_EC!

:resolve_stockdb_updater
rem Resolve updater without embedding non-ASCII filenames in this bat source.
set "STOCKDB_UPDATER="
if not exist "%STOCKDB_DIR%" (
  call :log WARN StockDB dir not found: %STOCKDB_DIR%
  exit /b 1
)
pushd "%STOCKDB_DIR%" > nul
for %%F in (*.exe) do (
  if /i not "%%~nxF"=="stockdb.exe" (
    if /i not "%%~nxF"=="stock_sdk.exe" (
      echo %%~nxF| findstr /i /b /c:"unins" > nul
      if errorlevel 1 set "STOCKDB_UPDATER=%STOCKDB_DIR%\%%~nxF"
    )
  )
)
popd > nul
if defined STOCKDB_UPDATER (
  call :log resolved StockDB updater: !STOCKDB_UPDATER!
  exit /b 0
)
call :log WARN could not resolve StockDB updater under %STOCKDB_DIR%
exit /b 1

:cleanup_stockdb_update_tasks
rem Remove legacy single daily task and current rebuildable update tasks.
rem Keep STOCKDB_SERVICE_TASK. Never put colon characters into /tn values.
for %%T in ("%STOCKDB_UPDATE_TASK_LEGACY%" "%STOCKDB_UPDATE_TASK_0700%" "%STOCKDB_UPDATE_TASK_1600%") do (
  schtasks /query /tn "%%~T" > nul 2>&1
  if not errorlevel 1 (
    schtasks /delete /tn "%%~T" /f > nul 2>&1
    if errorlevel 1 (
      call :log WARN unable to delete scheduled task %%~T
    ) else (
      call :log deleted scheduled task %%~T
    )
  )
)
exit /b 0

:ensure_stockdb_update_tasks
set "UPDATE_TASKS_EC=0"
if not exist "%TASK_SCRIPT%" (
  call :log WARN canonical startup script not found: %TASK_SCRIPT%
  exit /b 1
)
if not defined STOCKDB_UPDATER call :resolve_stockdb_updater
if not defined STOCKDB_UPDATER (
  call :log WARN skip update task registration: updater missing
  exit /b 1
)
call :register_daily_update_task "%STOCKDB_UPDATE_TASK_0700%" 07:00
if errorlevel 1 set "UPDATE_TASKS_EC=1"
call :register_daily_update_task "%STOCKDB_UPDATE_TASK_1600%" 16:00
if errorlevel 1 set "UPDATE_TASKS_EC=1"
exit /b !UPDATE_TASKS_EC!

:register_daily_update_task
rem Args: task name, HH:MM
rem Write a temp .ps1 then execute it. Avoid bat/schtasks quoting traps.
set "RT_NAME=%~1"
set "RT_TIME=%~2"
set "RT_STAMP=%RT_TIME::=%"
set "RT_PS1=%LOG_DIR%\register_update_%RT_STAMP%.ps1"
set "RT_ERR=%LOG_DIR%\schtasks_update_%RT_STAMP%.err"
call :log registering daily update task name=!RT_NAME! time=!RT_TIME!

> "!RT_PS1!" echo $ErrorActionPreference = 'Stop'
>> "!RT_PS1!" echo $name = $args[0]
>> "!RT_PS1!" echo $time = $args[1]
>> "!RT_PS1!" echo $script = $args[2]
>> "!RT_PS1!" echo $arg = ('/d /c "{0}" --stockdb-update' -f $script)
>> "!RT_PS1!" echo $action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument $arg
>> "!RT_PS1!" echo $trigger = New-ScheduledTaskTrigger -Daily -At $time
>> "!RT_PS1!" echo $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
>> "!RT_PS1!" echo try {
>> "!RT_PS1!" echo   Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -RunLevel Highest -Force ^| Out-Null
>> "!RT_PS1!" echo   Write-Output ('OK highest ' + $name)
>> "!RT_PS1!" echo   exit 0
>> "!RT_PS1!" echo } catch {
>> "!RT_PS1!" echo   try {
>> "!RT_PS1!" echo     Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -RunLevel Limited -Force ^| Out-Null
>> "!RT_PS1!" echo     Write-Output ('OK limited ' + $name)
>> "!RT_PS1!" echo     exit 0
>> "!RT_PS1!" echo   } catch {
>> "!RT_PS1!" echo     Write-Output $_.Exception.Message
>> "!RT_PS1!" echo     exit 1
>> "!RT_PS1!" echo   }
>> "!RT_PS1!" echo }

powershell -NoProfile -ExecutionPolicy Bypass -File "!RT_PS1!" "!RT_NAME!" "!RT_TIME!" "%TASK_SCRIPT%" > "!RT_ERR!" 2>&1
set "RT_EC=!errorlevel!"
if exist "!RT_ERR!" (
  for /f "usebackq delims=" %%E in ("!RT_ERR!") do call :log register-detail: %%E
)
if not "!RT_EC!"=="0" (
  call :log WARN unable to register update task !RT_NAME! exit_code=!RT_EC!
  exit /b 1
)
call :log StockDB update task registered !RT_NAME! at !RT_TIME!
exit /b 0

:ensure_stockdb_service_task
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
call :log service task command: !TASK_COMMAND!
schtasks /create /tn "%STOCKDB_SERVICE_TASK%" /tr "%TASK_COMMAND%" /sc onlogon /rl highest /f > "%LOG_DIR%\schtasks_service.err" 2>&1
if errorlevel 1 (
  call :log WARN unable to register StockDB service task - see schtasks_service.err
  if exist "%LOG_DIR%\schtasks_service.err" (
    for /f "usebackq delims=" %%E in ("%LOG_DIR%\schtasks_service.err") do call :log WARN schtasks-detail: %%E
  )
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
