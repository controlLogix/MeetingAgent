@echo off
REM MeetingAgent launcher
setlocal
cd /d "%~dp0"

REM ---------- pick a Python interpreter ----------
set "PYEXE="

REM Prefer the official py launcher with 3.11
where py >nul 2>nul
if not errorlevel 1 (
    py -3.11 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PYEXE=py -3.11"
)

REM Fallback: any 'python' on PATH that is not the Microsoft Store stub
if "%PYEXE%"=="" (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo %%P | findstr /i "WindowsApps" >nul
        if errorlevel 1 (
            set "PYEXE=%%P"
            goto :found
        )
    )
)
:found

if "%PYEXE%"=="" (
    echo.
    echo ERROR: No usable Python found. The 'python' on PATH is the Microsoft Store stub.
    echo.
    echo Install real Python 3.11 with one of:
    echo     winget install --id Python.Python.3.11 -e
    echo or download from https://www.python.org/downloads/
    echo.
    echo TIP: After installing, also disable the Store aliases at:
    echo     Settings ^> Apps ^> Advanced app settings ^> App execution aliases
    echo     ^(turn off the two "python.exe" / "python3.exe" entries^)
    echo.
    pause
    exit /b 1
)

echo Using Python: %PYEXE%

REM ---------- venv ----------
if not exist .venv\Scripts\python.exe (
    echo Creating virtual environment...
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo Failed to create venv with %PYEXE%.
        pause
        exit /b 1
    )
    call .venv\Scripts\activate.bat
    python -m pip install --upgrade pip
    pip install -r requirements.txt
    if errorlevel 1 (
        echo Dependency install failed.
        pause
        exit /b 1
    )
) else (
    call .venv\Scripts\activate.bat
)

REM ---------- ollama sanity check ----------
where ollama >nul 2>nul
if errorlevel 1 (
    echo.
    echo WARNING: 'ollama' not found on PATH. Install with:
    echo     winget install --id Ollama.Ollama -e
    echo Then run:  ollama pull llama3.1:8b-instruct-q4_K_M
    echo.
)

python main.py
endlocal
