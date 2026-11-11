@echo off
rem Zberace kurzov (Nike, Fortuna, Tipsport, DOXXbet, Tipos) v samostatnom okne Chrome (Windows). Dvojklik spusti, zatvorenie tohto okna zastavi.
rem Bet365 tento balik NEZBIERA (ma vlastny program); ak uz bezi jeho okno Chrome, zberace sa pripoja k nemu a otvoria si vlastne karty.
setlocal
title Surebet zberace
cd /d "%~dp0"
set PORT=9222
set "PROFILE=%USERPROFILE%\surebet\bet365-profil"

where node >nul 2>&1
if errorlevel 1 goto nonode
node -e "process.exit(typeof WebSocket==='function'&&typeof fetch==='function'?0:1)" 2>nul
if errorlevel 1 goto nonode

if exist config.json goto haveconfig
echo Prve spustenie - nastavenie. Ulozi sa len v tomto pocitaci, subor config.json.
set "SB_S="
set /p "SB_S=Adresa servera [http://161.97.76.215:8090]: "
if "%SB_S%"=="" set "SB_S=http://161.97.76.215:8090"
echo Token najdes v paneli: Zdravie - Chrome rozsirenie - nastavenie - Token. Je rovnaky ako v rozsireni.
set "SB_T="
set /p "SB_T=Vloz token a stlac Enter: "
if "%SB_T%"=="" goto notoken
node -e "require('fs').writeFileSync('config.json',JSON.stringify({server:process.env.SB_S.trim(),token:process.env.SB_T.trim(),sites:['nike','fortuna','tipsport','doxxbet','tipos'],nike_rps:10,nike_round_sec:5,doxx_rps:1.5,tipos_rps:10,tipos_list_sec:5},null,1))"
if errorlevel 1 goto fail
set "SB_T="
cls
:haveconfig

node -e "fetch('http://127.0.0.1:%PORT%/json/version',{signal:AbortSignal.timeout(2000)}).then(()=>process.exit(0),()=>process.exit(1))"
if not errorlevel 1 goto running
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" goto nochrome
set FIRST=0
if not exist "%PROFILE%" set FIRST=1
if not exist "%PROFILE%" mkdir "%PROFILE%"
echo Spustam samostatne okno Chrome. Vlastny profil: %PROFILE%
rem Ladiaci port pocuva len na tomto pocitaci (127.0.0.1). Bezny Chrome s tvojim profilom ostava nedotknuty.
rem Uvodna stranka: Bet365 len ked ho program ma zbierat (kvoli prihlaseniu); inak prazdna.
set "START=https://www.365365104.com/"
set NEEDLOGIN=1
node -e "let c={};try{c=JSON.parse(require('fs').readFileSync('config.json','utf8'))}catch(e){};const s=Array.isArray(c.sites)?c.sites:['bet365'];process.exit(s.includes('bet365')?0:1)"
if errorlevel 1 set "START=about:blank"
if errorlevel 1 set NEEDLOGIN=0
start "" "%CHROME%" --remote-debugging-port=%PORT% --user-data-dir="%PROFILE%" --no-first-run --no-default-browser-check --window-size=1100,900 "%START%"
node -e "(async()=>{for(let i=0;i<20;i++){try{await fetch('http://127.0.0.1:%PORT%/json/version',{signal:AbortSignal.timeout(2000)});process.exit(0)}catch(e){await new Promise(r=>setTimeout(r,1000))}}process.exit(1)})()"
if errorlevel 1 goto noport
if "%FIRST%"=="0" goto running
if "%NEEDLOGIN%"=="0" goto running
echo.
echo PRVE SPUSTENIE: v okne Chrome, ktore sa otvorilo, sa prihlas na Bet365. Heslo zadavas len ty.
echo Az ked budes prihlaseny, stlac v tomto okne lubovolny klaves - potom automat zacne citat.
pause >nul

:running
echo.
echo Zberace bezia. Okna Chrome, ktore si program otvori, nechaj otvorene - mozu byt prekryte alebo male. Ostatnych kariet sa nedotyka.
echo Na stavkovkach sa NEPRIHLASUJ. Zastavenie: zavri toto okno. Pocitac nesmie zaspat.
echo.
:loop
node main.mjs
if %errorlevel%==75 goto again
echo.
echo Program skoncil.
pause
exit /b 0
:again
rem 75 = nova verzia programu, spustit znova
timeout /t 1 /nobreak >nul
goto loop

:nonode
echo Chyba Node.js vo verzii 22 alebo novsej.
echo Otvorim stranku nodejs.org - stiahni a nainstaluj verziu LTS, potom spusti tento subor znova.
start "" "https://nodejs.org/"
pause
exit /b 1
:notoken
echo Token je prazdny.
pause
exit /b 1
:nochrome
echo Nenasiel som Google Chrome. Nainstaluj ho z google.com/chrome a spusti tento subor znova.
pause
exit /b 1
:noport
echo Chrome sa nespustil s ladiacim portom. Zavri vsetky okna Chrome, ktore otvoril tento program, a skus znova.
pause
exit /b 1
:fail
echo Nastavenie sa nepodarilo ulozit.
pause
exit /b 1
