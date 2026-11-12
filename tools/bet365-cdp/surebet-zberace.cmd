@echo off
rem Surebet zberace (Nike, Fortuna, Tipsport, DOXXbet, Tipos) - Windows: dvojklik na tento subor.
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0surebet-zberace.ps1"
if errorlevel 1 pause
