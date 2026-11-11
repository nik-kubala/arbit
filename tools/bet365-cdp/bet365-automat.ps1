# Bet365 automat v samostatnom okne Chrome – Windows. Spúšťa sa dvojklikom na bet365-automat.cmd.
# Ctrl+C (alebo zatvorenie čierneho okna) zastaví program; okno Chrome ostane otvorené.
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location -LiteralPath $PSScriptRoot
$Port = 9222
$ProfDir = Join-Path $env:USERPROFILE 'surebet\bet365-profil'

function Pause-Exit($msg) { if ($msg) { Write-Host $msg }; Read-Host 'Stlač Enter na zatvorenie' | Out-Null; exit 1 }

# Node.js 22+ (vstavané fetch a WebSocket)
$nodeOk = $false
try { & node -e "process.exit(typeof(WebSocket)=='function'&&typeof(fetch)=='function'?0:1)" 2>$null; $nodeOk = ($LASTEXITCODE -eq 0) } catch {}
if (-not $nodeOk) {
  Write-Host 'Chýba Node.js vo verzii 22 alebo novšej.'
  Write-Host 'Otvorím stránku nodejs.org – stiahni a nainštaluj verziu LTS (Windows Installer .msi), potom spusti tento súbor znova.'
  Start-Process 'https://nodejs.org/'
  Pause-Exit ''
}

# Čítačka stránky musí byť pri programe
if (-not (Test-Path 'bet365-dom.js') -and -not (Test-Path '..\..\extension\bet365-dom.js') -and -not (Test-Path '..\chrome-rozsirenie\bet365-dom.js')) {
  Pause-Exit 'Chýba súbor bet365-dom.js – má byť v tom istom priečinku ako tento program.'
}

# Prvé spustenie: adresa servera a token (uloží sa len v tomto počítači, config.json)
$cfg = $null
if (Test-Path 'config.json') { try { $cfg = Get-Content 'config.json' -Raw | ConvertFrom-Json } catch {} }
if (-not $cfg -or -not $cfg.token) {
  Write-Host 'Prvé spustenie – nastavenie (uloží sa len v tomto počítači, súbor config.json).'
  $s = Read-Host 'Adresa servera [http://161.97.76.215:8090]'
  if (-not $s) { $s = 'http://161.97.76.215:8090' }
  Write-Host 'Token nájdeš v paneli: Zdravie -> Chrome rozšírenie – nastavenie -> Token (rovnaký ako v rozšírení).'
  $sec = Read-Host 'Vlož token (nezobrazí sa) a stlač Enter' -AsSecureString
  $t = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
  if (-not $t) { Pause-Exit 'Token je prázdny.' }
  $json = @{ server = $s.Trim(); token = $t.Trim() } | ConvertTo-Json -Compress
  [IO.File]::WriteAllText((Join-Path $PSScriptRoot 'config.json'), $json, (New-Object Text.UTF8Encoding $false))
}

function Port-Up { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/json/version" | Out-Null; $true } catch { $false } }

function Start-AutomatChrome {
  $chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
  ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
  if (-not $chrome) {      # iné miesto inštalácie: Windows si ho pamätá v registri (App Paths)
    foreach ($k in 'HKCU:', 'HKLM:', 'HKLM:\SOFTWARE\WOW6432Node') {
      $root = if ($k -like '*WOW*') { $k } else { "$k\SOFTWARE" }
      try { $v = (Get-ItemProperty "$root\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe" -ErrorAction Stop).'(default)' } catch { $v = $null }
      if ($v -and (Test-Path $v.Trim('"'))) { $chrome = $v.Trim('"'); break }
    }
  }
  if (-not $chrome) { Pause-Exit 'Nenašiel som Google Chrome (chrome.exe). Nainštaluj Google Chrome a spusti znova.' }
  Write-Host "Spúšťam samostatné okno Chrome (vlastný profil: $ProfDir)…"
  New-Item -ItemType Directory -Force -Path $ProfDir | Out-Null
  # Ladiaci port počúva len na tomto počítači (127.0.0.1). Bežný Chrome s tvojím profilom ostáva nedotknutý.
  Start-Process -FilePath $chrome -ArgumentList @("--remote-debugging-port=$Port", "--user-data-dir=`"$ProfDir`"",
    '--no-first-run', '--no-default-browser-check', '--window-size=1100,900',
    # 11. 11. 2026 (Windows, namerané): prekryté okná dostali od Chrome prioritu procesora „Idle“ a stránka sa kreslila
    # 11–43 s namiesto 6 s. Tieto prepínače (rovnaké, aké štandardne používa puppeteer) spomaľovanie okien na pozadí vypnú.
    '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
    '--disable-features=CalculateNativeWinOcclusion', 'https://www.365365104.com/')
  for ($i = 0; $i -lt 15; $i++) { Start-Sleep -Seconds 1; if (Port-Up) { break } }
  if (-not (Port-Up)) { Write-Host 'Chrome zatiaľ neodpovedá na ladiacom porte – program to bude skúšať sám každých 5 s.' }
}
if (-not (Port-Up)) { Start-AutomatChrome }

# Počítač neusne, kým program beží (ako caffeinate na Macu). Monitor sa môže vypnúť.
try {
  Add-Type -Namespace Sb -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint f);'
  [Sb.Power]::SetThreadExecutionState([uint32]2147483649) | Out-Null    # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
} catch {}

Write-Host ''
Write-Host 'Automat beží. V okne Chrome, ktoré sa otvorilo, sa prihlás na Bet365 – heslo zadávaš len ty.'
Write-Host 'Program si otvorí vlastné okná (nechaj ich otvorené, môžu byť prekryté); ostatných kariet sa nedotýka. Zastavenie: Ctrl+C.'
Write-Host ''
$env:SUREBET_RELAUNCH = '1'     # program smie skončiť s kódom 76, keď Chrome automatu minútu nebeží – tu ho spustíme znova
while ($true) {
  & node main.mjs
  if ($LASTEXITCODE -eq 76) {             # 76 = Chrome automatu spadol alebo bol zatvorený: spustiť ho znova (dlhodobý beh bez dozoru)
    Write-Host 'Chrome automatu nebeží – spúšťam ho znova. Ak treba, prihlás sa v ňom na Bet365 (heslo zadávaš len ty).'
    if (-not (Port-Up)) { Start-AutomatChrome }
    Start-Sleep -Seconds 2
    continue
  }
  if ($LASTEXITCODE -ne 75) { break }     # 75 = nová verzia programu, spustiť znova
  Start-Sleep -Seconds 1
}
Read-Host 'Program skončil – stlač Enter na zatvorenie' | Out-Null
