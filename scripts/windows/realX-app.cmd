@echo off
rem Double-click to start realX in its own window. Closing that window stops the studio.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0realX-app.ps1" %*
