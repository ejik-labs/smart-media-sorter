@echo off
rem Smart Media Sorter launcher (no console window).
cd /d "%~dp0"
where pythonw >nul 2>nul
if errorlevel 1 (
    echo pythonw not found. Install Python or run: python sorter.py
    pause
    exit /b 1
)
start "" pythonw "sorter.py"
