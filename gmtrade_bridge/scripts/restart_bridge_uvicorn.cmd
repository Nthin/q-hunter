@echo off
rem Restart ONLY the gmtrade_bridge uvicorn process.
rem Leaves Goldminer3 / stockdb.exe / gm_api_agent untouched.
rem ASCII-only and CRLF on purpose (see docs/datasource/free-stockdb-datasource-api.md sec.4).
setlocal
set "ROOT=%~dp0..\.."
pushd "%ROOT%"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "LOGDIR=%ROOT%\gmtrade_bridge\logs"
echo [%DATE% %TIME%] restart bridge uvicorn >> "%LOGDIR%\gmtrade_bridge.err"
"%ROOT%\gmtrade_bridge\.venv\Scripts\python.exe" -m uvicorn gmtrade_bridge.main:app --host 0.0.0.0 --port 4400 >> "%LOGDIR%\gmtrade_bridge.log" 2>> "%LOGDIR%\gmtrade_bridge.err"
popd
endlocal
