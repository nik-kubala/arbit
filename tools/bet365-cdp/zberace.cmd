@echo off
rem Surebet zberace (Nike, Fortuna, Tipsport, DOXXbet, Tipos) - Windows. Dvojklik na tento subor.
rem Zberace maju VLASTNY Chrome (port 9223, vlastny profil), oddeleny od Bet365 automatu (port 9222).
title Surebet zberace
cd /d "%~dp0"
if not exist "main.mjs" goto nofiles
set PORT=9223
set SUREBET_CDP_PORT=9223
set SUREBET_RELAUNCH=1
set "PROFILE=%USERPROFILE%\surebet\zberace-profil"

where node >nul 2>&1
if errorlevel 1 goto nonode

if exist "config.json" goto haveconfig
echo Prve spustenie - nastavenie. Ulozi sa len v tomto pocitaci, subor config.json.
set "SB_S=http://161.97.76.215:8090"
echo Token najdes v paneli: Zdravie - Chrome rozsirenie - nastavenie - Token. Je rovnaky ako v rozsireni.
set "SB_T="
set /p "SB_T=Vloz token a stlac Enter: "
if "%SB_T%"=="" goto notoken
node -e "require('fs').writeFileSync('config.json',JSON.stringify({server:process.env.SB_S.trim(),token:process.env.SB_T.trim(),sites:['nike','fortuna','tipsport','doxxbet','tipos'],nike_rps:10,nike_round_sec:5,doxx_rps:1.5,tipos_rps:10,tipos_list_sec:5}))"
if errorlevel 1 goto fail
set "SB_T="
cls
:haveconfig

:chrome
node -e "fetch('http://127.0.0.1:9223/json/version').then(function(){process.exit(0)},function(){process.exit(1)})"
if not errorlevel 1 goto running
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" goto nochrome
if not exist "%PROFILE%" mkdir "%PROFILE%"
echo Spustam samostatne okno Chrome pre zberace. Profil: %PROFILE%
start "" "%CHROME%" --remote-debugging-port=%PORT% --user-data-dir="%PROFILE%" --no-first-run --no-default-browser-check --window-size=1100,900 --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-background-timer-throttling --disable-features=CalculateNativeWinOcclusion about:blank
timeout /t 6 /nobreak >nul

:running
echo.
echo Zberace bezia. Okna Chrome, ktore si program otvori, nechaj otvorene. Na stavkovkach sa NEPRIHLASUJ.
echo Zastavenie: zavri toto okno. Hlasenia su aj v subore automat.log v tomto priecinku.
echo.
:loop
node main.mjs
if "%errorlevel%"=="75" goto again
if "%errorlevel%"=="76" goto chrome
echo.
echo Program skoncil (kod %errorlevel%). Ak to nebolo naschval, odfot toto okno.
pause
exit /b
:again
timeout /t 1 /nobreak >nul
goto loop

:nofiles
echo.
echo CHYBA: v tomto priecinku nie su subory programu: %~dp0
echo Subor si pravdepodobne spustil priamo zo ZIP-u. ZIP najprv rozbal (pravym tlacidlom - Extrahovat vsetko)
echo a spusti zberace.cmd az z rozbaleneho priecinka.
echo.
pause
exit /b
:nonode
echo Chyba Node.js. Nainstaluj verziu LTS z nodejs.org a spusti tento subor znova.
pause
exit /b
:notoken
echo Token je prazdny.
pause
exit /b
:nochrome
echo Nenasiel som Google Chrome.
pause
exit /b
:fail
echo Nastavenie sa nepodarilo ulozit.
pause
exit /b
