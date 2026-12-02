@echo off
rem Voyager start script (Windows): index repos with codebase-memory-mcp, then export each graph.
rem Usage: run.bat <path> <instrument-dir> [timeout-seconds] [index_repository flags...]
rem   <path> is a repo (has .git)   -> index it         (Voyager `run: onEach`)
rem   <path> is a folder of repos   -> index each subfolder (`run: once`, default)
rem   timeout-seconds: max indexing time per repo (default 600, 0 = none); on timeout the repo is marked failed
rem Results (JSON only): <instrument-dir>\results\<repoName>\{nodes.jsonl, edges.jsonl, summary.json, index.json}
rem The SQLite graph DB stays in the cache dir on this machine, is read by export.py, then deleted.
setlocal EnableExtensions EnableDelayedExpansion
set "TARGET=%~1"
set "INST=%~2"
shift & shift
set "CBM_TIMEOUT=600"
set "ARG3=%~1"
if defined ARG3 (
  set "NONNUM="
  for /f "delims=0123456789" %%A in ("!ARG3!") do set "NONNUM=1"
  if not defined NONNUM (set "CBM_TIMEOUT=!ARG3!" & shift)
)
set "OPTS="
:collect
if "%~1"=="" goto opts_done
set "OPTS=!OPTS! %1"
shift
goto collect
:opts_done

set "RID=windows-amd64"
if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "RID=windows-arm64"
if /I "%PROCESSOR_ARCHITEW6432%"=="ARM64" set "RID=windows-arm64"
set "BIN=%INST%\bin\%RID%\codebase-memory-mcp.exe"
if not exist "%BIN%" (echo cbm: no binary for %RID% at %BIN% 1>&2 & exit /b 1)

set "CBM_CACHE_DIR=%INST%\.cbm-cache"
if not exist "%CBM_CACHE_DIR%" mkdir "%CBM_CACHE_DIR%"

set "PY="
py -3 --version >nul 2>nul && set "PY=py -3"
if not defined PY (python --version >nul 2>nul && set "PY=python")
if not defined PY (echo cbm: Python 3.8+ is required ^(exports the graph DB to JSON^) 1>&2 & exit /b 1)

set /a TOTAL=0
set /a FAILED=0
if exist "%TARGET%\.git" (
  call :index_one "%TARGET%"
) else (
  set "ANY="
  for /d %%D in ("%TARGET%\*") do (
    set "N=%%~nxD"
    if not "!N:~0,1!"=="." (set "ANY=1" & call :index_one "%%~fD")
  )
  if not defined ANY call :index_one "%TARGET%"
)
set /a OK=TOTAL-FAILED
echo cbm: done, %OK%/%TOTAL% indexed
if %FAILED% GTR 0 exit /b 1
exit /b 0

:index_one
set "REPO=%~1"
set "NAME=%~nx1"
set "OUT=%INST%\results\%NAME%"
set "DB=%CBM_CACHE_DIR%\%NAME%.db"
set /a TOTAL+=1
if exist "%OUT%" rmdir /s /q "%OUT%"
del /q "%DB%" "%DB%-wal" "%DB%-shm" "%CBM_CACHE_DIR%\%NAME%.export.db" 2>nul
mkdir "%OUT%"
echo cbm: [%RID%] indexing %NAME% (%REPO%)
rem Run the index under a watchdog (PowerShell): kill the process tree after CBM_TIMEOUT s (0 = no limit).
set "CBM_ARGS=cli --quiet index_repository --repo-path "%REPO%" --name "%NAME%" %OPTS%"
set "CBM_OUTFILE=%OUT%\index.json"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Start-Process -FilePath $env:BIN -ArgumentList $env:CBM_ARGS -RedirectStandardOutput $env:CBM_OUTFILE -NoNewWindow -PassThru; $null = $p.Handle; $ms = [int]$env:CBM_TIMEOUT * 1000; if ($ms -le 0) { $ms = -1 }; if (-not $p.WaitForExit($ms)) { taskkill /T /F /PID $p.Id | Out-Null; exit 124 }; exit $p.ExitCode"
set "RC=%errorlevel%"
if "%RC%"=="124" (echo cbm: %NAME% timed out after %CBM_TIMEOUT% s, CBM stopped 1>&2 & del /q "%DB%" "%DB%-wal" "%DB%-shm" 2>nul & goto fail)
if not "%RC%"=="0" goto fail
if not exist "%DB%" (echo cbm: expected graph DB not found: %DB% 1>&2 & goto fail)
rem The one-shot CLI starts a temporary daemon that exits ~1 s later and holds the DB open until then.
rem Wait for it (Windows renames a file only once nothing holds it), max 60 s, then export and delete the DB.
set /a TRIES=0
:wait_retry
ren "%DB%" "%NAME%.export.db" >nul 2>nul
if not errorlevel 1 goto released
set /a TRIES+=1
if %TRIES% GEQ 30 (echo cbm: %NAME%.db still held by the CBM daemon 1>&2 & goto fail)
timeout /t 2 /nobreak >nul
goto wait_retry
:released
set "XDB=%CBM_CACHE_DIR%\%NAME%.export.db"
%PY% "%INST%\scripts\export.py" "%XDB%" "%OUT%" "%REPO%" || goto fail
del /q "%XDB%" "%DB%-wal" "%DB%-shm" 2>nul
exit /b 0
:fail
set /a FAILED+=1
echo cbm: FAILED %NAME% 1>&2
exit /b 0
