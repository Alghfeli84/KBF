# KBF agent installer for Windows. Run in PowerShell "as Administrator" from the KBF folder:
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
# It installs the Python packages, then registers two scheduled tasks for the logged-in user:
#   KBF-Agent    starts the agent at logon and restarts it if it stops
#   KBF-Watchdog every 5 minutes starts the agent again if it is not running
# The agent runs in your desktop session so that MT4/MT5 windows it starts are visible.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "Python is not installed. Install Python 3.11+ from python.org (tick 'Add to PATH'), then run this again." -ForegroundColor Red
    exit 1
}
if (-not (Test-Path "$root\config.yaml")) {
    Copy-Item "$root\config.example.yaml" "$root\config.yaml"
    Write-Host "Created config.yaml - edit it, then run this script again." -ForegroundColor Yellow
    notepad "$root\config.yaml"
    exit 0
}
if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
    Write-Host "Claude Code is not installed: the maintenance agent will run with free repairs only." -ForegroundColor Yellow
    Write-Host "Install it (see README), run 'claude' once and log in with your Claude account, then run this again." -ForegroundColor Yellow
}
foreach ($v in "KBF_SHARED_SECRET", "KBF_TELEGRAM_TOKEN") {
    if (-not [Environment]::GetEnvironmentVariable($v, "User")) {
        Write-Host "Missing $v. Set it with:  setx $v ""value""   (see README)" -ForegroundColor Yellow
    }
}

python -m venv "$root\.venv"
& "$root\.venv\Scripts\python.exe" -m pip install --upgrade pip -q
& "$root\.venv\Scripts\python.exe" -m pip install -r "$root\requirements.txt" -q

$pyw = "$root\.venv\Scripts\pythonw.exe"
$user = "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest

$agent = New-ScheduledTaskAction -Execute $pyw -Argument "-m kbf_agent run --config `"$root\config.yaml`"" -WorkingDirectory $root
Register-ScheduledTask -TaskName "KBF-Agent" -Action $agent -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $user) `
    -Settings $settings -Principal $principal -Force | Out-Null

# Watchdog: starting the task again is harmless; MultipleInstances IgnoreNew keeps only one copy.
$wd = New-ScheduledTaskAction -Execute "schtasks.exe" -Argument "/Run /TN KBF-Agent"
$wdTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "KBF-Watchdog" -Action $wd -Trigger $wdTrigger -Settings $settings `
    -Principal $principal -Force | Out-Null

# Let the other PC on the local network reach this agent (not the internet: do not forward this port on the router).
$port = (Select-String -Path "$root\config.yaml" -Pattern "listen_port:\s*(\d+)").Matches.Groups[1].Value
if (-not $port) { $port = 8765 }
if (-not (Get-NetFirewallRule -DisplayName "KBF Agent" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "KBF Agent" -Direction Inbound -Protocol TCP -LocalPort $port `
        -Profile Private,Domain -Action Allow | Out-Null
}

# Keep the PC awake (a sleeping PC cannot be repaired by anything).
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

Start-ScheduledTask -TaskName "KBF-Agent"
Write-Host "Installed. The agent is running; check Telegram for its 'started' message." -ForegroundColor Green
Write-Host "Test without changing anything:  .venv\Scripts\python.exe -m kbf_agent check"
