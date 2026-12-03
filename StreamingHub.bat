@echo off
rem StreamingHub — launches the app with no console window.
rem Pass --debug to open WebView2 devtools.
cd /d "%~dp0src"
start "" pythonw app.py %*
exit /b
