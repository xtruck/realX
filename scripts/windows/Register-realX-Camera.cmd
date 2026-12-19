@echo off
setlocal
set "REG_EXE="
if exist "%~dp0_internal\vcam_mf\realx_vcam_register.exe" (
  set "REG_EXE=%~dp0_internal\vcam_mf\realx_vcam_register.exe"
) else if exist "%~dp0vcam_mf\realx_vcam_register.exe" (
  set "REG_EXE=%~dp0vcam_mf\realx_vcam_register.exe"
) else if exist "%~dp0..\..\native\vcam_mf\build\Release\realx_vcam_register.exe" (
  set "REG_EXE=%~dp0..\..\native\vcam_mf\build\Release\realx_vcam_register.exe"
)
if not defined REG_EXE (
  echo [realX] Erreur: realx_vcam_register.exe introuvable.
  pause
  exit /b 1
)
echo [realX] Enregistrement de la camera virtuelle native Media Foundation (realX)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%REG_EXE%' -ArgumentList 'install' -Verb RunAs -Wait"
echo [realX] Verification...
"%REG_EXE%" probe
if %ERRORLEVEL% EQU 0 (
  echo [realX] SUCCES: la camera native "realX" est prete pour WhatsApp, Chrome, Zoom et Teams !
) else (
  echo [realX] L'enregistrement necessite les droits Administrateur.
)
pause
