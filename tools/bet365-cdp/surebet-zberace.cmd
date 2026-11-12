@echo off
rem Surebet zberace (Nike, Fortuna, Tipsport, DOXXbet, Tipos) - Windows: dvojklik na tento subor.
title Surebet zberace
cd /d "%~dp0"
if not exist "surebet-zberace.ps1" goto nofiles
if not exist "main.mjs" goto nofiles
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0surebet-zberace.ps1"
echo.
echo Spustac skoncil (kod %errorlevel%). Ak to nebolo naschval, odfot toto okno.
pause
exit /b
:nofiles
echo.
echo CHYBA: v tomto priecinku nie su subory programu:
echo   %~dp0
echo.
echo Subor si pravdepodobne spustil priamo zo ZIP-u. Postup:
echo   1. Zavri toto okno.
echo   2. Na subor surebet-zberace.zip klikni PRAVYM tlacidlom - Extrahovat vsetko - Extrahovat.
echo   3. Otvor priecinok, ktory vznikol, a az tam spusti surebet-zberace.cmd.
echo.
pause
