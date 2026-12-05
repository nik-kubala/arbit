# Surebet zberace (Nike, Fortuna, Tipsport, DOXXbet, Tipos) v samostatnom okne Chrome - Windows.
# Spusta sa dvojklikom na surebet-zberace.cmd. Zatvorenie cierneho okna program zastavi; okno Chrome ostane otvorene.
# Bet365 tento balik NEZBIERA (ma vlastny program). Zberace maju VLASTNY Chrome (port 9223, vlastny profil), aby sa s oknami
# Bet365 automatu (port 9222) nebili o vykon - 12. 11. 2026: v spolocnom Chrome isli na PC 5-25x pomalsie nez na Macu.
# Subor je naschval bez diakritiky (funguje pri kazdom nastaveni Windows).
$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
Set-Location -LiteralPath $PSScriptRoot
$Port = 9223
$env:SUREBET_CDP_PORT = "$Port"
$ProfDir = Join-Path $env:USERPROFILE 'surebet\zberace-profil'

function Pause-Exit($msg) { if ($msg) { Write-Host $msg }; Read-Host 'Stlac Enter na zatvorenie' | Out-Null; exit 1 }

Write-Host 'Surebet zberace - priecinok:' $PSScriptRoot

# Subory programu musia byt rozbalene v tomto priecinku (nie spustene priamo zo ZIP suboru)
$need = 'main.mjs', 'core.mjs', 'cdp.mjs', 'nike.mjs', 'fortuna.mjs', 'doxx.mjs', 'tipsport.mjs', 'tipos.mjs', 'tipsport-gateway.mjs', 'tipsport-cells.mjs', 'tipsport-plan.mjs', 'tipsport-verify.mjs'
$missing = @($need | Where-Object { -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $_)) })
if ($missing.Count -gt 0) {
  Write-Host 'Chybaju subory programu:' ($missing -join ', ')
  Pause-Exit 'Rozbal CELY ZIP do jedneho priecinka (pravym tlacidlom na ZIP - Extrahovat vsetko) a spusti surebet-zberace.cmd z toho priecinka.'
}

# Node.js 22+ (vstavane fetch a WebSocket)
$nodeOk = $false
try { & node -e "process.exit(typeof(WebSocket)=='function'&&typeof(fetch)=='function'?0:1)" 2>$null; $nodeOk = ($LASTEXITCODE -eq 0) } catch {}
if (-not $nodeOk) {
  Write-Host 'Chyba Node.js vo verzii 22 alebo novsej.'
  Write-Host 'Otvorim stranku nodejs.org - stiahni a nainstaluj verziu LTS (Windows Installer .msi), potom spusti tento subor znova.'
  Start-Process 'https://nodejs.org/'
  Pause-Exit ''
}

# Prve spustenie: adresa servera a token (ulozi sa len v tomto pocitaci, config.json)
$cfg = $null
if (Test-Path 'config.json') { try { $cfg = Get-Content 'config.json' -Raw | ConvertFrom-Json } catch {} }
if (-not $cfg -or -not $cfg.token) {
  Write-Host 'Prve spustenie - nastavenie (ulozi sa len v tomto pocitaci, subor config.json).'
  $s = Read-Host 'Adresa servera [http://161.97.76.215:8090]'
  if (-not $s) { $s = 'http://161.97.76.215:8090' }
  Write-Host 'Token najdes v paneli: Zdravie - Chrome rozsirenie - nastavenie - Token (rovnaky ako v rozsireni).'
  $sec = Read-Host 'Vloz token (nezobrazi sa) a stlac Enter' -AsSecureString
  $t = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
  if (-not $t) { Pause-Exit 'Token je prazdny.' }
  $json = [ordered]@{ server = $s.Trim(); token = $t.Trim(); sites = @('nike', 'fortuna', 'tipsport', 'doxxbet', 'tipos');
    nike_rps = 10; nike_round_sec = 5; doxx_rps = 1.5; tipos_rps = 10; tipos_list_sec = 5 } | ConvertTo-Json -Compress
  [IO.File]::WriteAllText((Join-Path $PSScriptRoot 'config.json'), $json, (New-Object Text.UTF8Encoding $false))
}

function Port-Up { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/json/version" | Out-Null; $true } catch { $false } }

function Start-AutomatChrome {
  $chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
  ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
  if (-not $chrome) {      # ine miesto instalacie: Windows si ho pamata v registri (App Paths)
    foreach ($k in 'HKCU:', 'HKLM:', 'HKLM:\SOFTWARE\WOW6432Node') {
      $root = if ($k -like '*WOW*') { $k } else { "$k\SOFTWARE" }
      try { $v = (Get-ItemProperty "$root\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction Stop).'(default)' } catch { $v = $null }
      if ($v -and (Test-Path $v.Trim('"'))) { $chrome = $v.Trim('"'); break }
    }
  }
  if (-not $chrome) { Pause-Exit 'Nenasiel som Google Chrome (chrome.exe). Nainstaluj Google Chrome a spusti znova.' }
  Write-Host "Spustam samostatne okno Chrome (vlastny profil: $ProfDir)..."
  New-Item -ItemType Directory -Force -Path $ProfDir | Out-Null
  # Ladiaci port pocuva len na tomto pocitaci (127.0.0.1). Bezny Chrome s tvojim profilom ostava nedotknuty.
  # Prepinace proti spomalovaniu prekrytych okien su rovnake ako v bet365-automat.ps1 (namerane 11. 11. 2026).
  Start-Process -FilePath $chrome -ArgumentList @("--remote-debugging-port=$Port", "--user-data-dir=`"$ProfDir`"",
    '--no-first-run', '--no-default-browser-check', '--window-size=1100,900',
    '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
    '--disable-features=CalculateNativeWinOcclusion', 'about:blank')
  for ($i = 0; $i -lt 15; $i++) { Start-Sleep -Seconds 1; if (Port-Up) { break } }
  if (-not (Port-Up)) { Write-Host 'Chrome zatial neodpoveda na ladiacom porte - program to bude skusat sam kazdych 5 s.' }
}
if (Port-Up) { Write-Host 'Chrome zberacov uz bezi - pripajam sa k nemu.' } else { Start-AutomatChrome }

# Pocitac neusne, kym program bezi. Monitor sa moze vypnut.
try {
  Add-Type -Namespace Sb -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint f);'
  [Sb.Power]::SetThreadExecutionState([uint32]2147483649) | Out-Null    # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
} catch {}

Write-Host ''
Write-Host 'Zberace bezia. Okna Chrome, ktore si program otvori, nechaj otvorene (mozu byt prekryte). Ostatnych kariet sa nedotyka.'
Write-Host 'Na stavkovkach sa NEPRIHLASUJ. Zastavenie: zavri toto okno. Hlasenia programu su aj v subore automat.log v tomto priecinku.'
Write-Host ''
$env:SUREBET_RELAUNCH = '1'     # program smie skoncit s kodom 76, ked Chrome minutu nebezi - tu ho spustime znova
while ($true) {
  & node main.mjs
  $code = $LASTEXITCODE
  if ($code -eq 76) {
    Write-Host 'Chrome zberacov nebezi - spustam ho znova.'
    if (-not (Port-Up)) { Start-AutomatChrome }
    Start-Sleep -Seconds 2
    continue
  }
  if ($code -ne 75) { break }     # 75 = nova verzia programu, spustit znova
  Start-Sleep -Seconds 1
}
Write-Host "Program skoncil (kod $code). Ak to nebolo naschval, odfot toto okno alebo posli subor automat.log."
Read-Host 'Stlac Enter na zatvorenie' | Out-Null
