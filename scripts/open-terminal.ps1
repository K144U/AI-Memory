<# Open the scoped vault terminal over SSH; no long-lived bearer token leaves Ghostshell. #>
param(
    [string]$RemoteHost='ghostshell-memory',
    [ValidateSet('owner','work','personal')][string]$Profile='owner',
    [int]$LocalPort=18765,
    [switch]$NoBrowser
)
$ErrorActionPreference='Stop'
if ($RemoteHost -notmatch '^[A-Za-z0-9_.@-]+$' -or $LocalPort -lt 1024 -or $LocalPort -gt 65535) { throw 'Invalid SSH alias or local port.' }
$remoteHome=(& ssh -o BatchMode=yes $RemoteHost pwd | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $remoteHome -notmatch '^/[A-Za-z0-9_./-]+$') { throw 'SSH preflight failed.' }
$stateDir=Join-Path $env:LOCALAPPDATA 'PortableAIMemory\terminal'
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
$stateFile=Join-Path $stateDir "tunnel-$RemoteHost-$LocalPort.json"
$tunnel=$null
if (Test-Path -LiteralPath $stateFile) {
    $saved=Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
    $processInfo=Get-CimInstance Win32_Process -Filter "ProcessId=$($saved.pid)" -ErrorAction SilentlyContinue
    if ($processInfo -and $processInfo.Name -eq 'ssh.exe' -and $processInfo.CommandLine.Contains("127.0.0.1:${LocalPort}:127.0.0.1:8765") -and $processInfo.CommandLine.Contains($RemoteHost)) { $tunnel=Get-Process -Id $saved.pid }
}
if (-not $tunnel) {
    $forward='127.0.0.1:{0}:127.0.0.1:8765' -f $LocalPort
    $sshPath=(Get-Command ssh.exe).Source
    $tunnel=Start-Process -FilePath $sshPath -ArgumentList @('-N','-T','-o','BatchMode=yes','-o','ExitOnForwardFailure=yes','-L',$forward,$RemoteHost) -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $stateDir "ssh-$LocalPort.log")
    Start-Sleep -Milliseconds 600
    if ($tunnel.HasExited) { throw "SSH tunnel could not start. Port $LocalPort may be in use. Try -LocalPort 18766." }
    @{pid=$tunnel.Id;host=$RemoteHost;port=$LocalPort} | ConvertTo-Json | Set-Content -LiteralPath $stateFile
}
$base="http://127.0.0.1:$LocalPort"
$ready=$false
for ($attempt=0; $attempt -lt 30; $attempt++) {
    try { $check=Invoke-RestMethod -Uri "$base/health" -TimeoutSec 2; if ($check.status -eq 'ok') {$ready=$true;break} } catch { }
    Start-Sleep -Milliseconds 250
}
if (-not $ready) { throw 'Tunnel started but the memory service is unavailable. Inspect ai-memory.service.' }
$raw=(& ssh -o BatchMode=yes $RemoteHost "$remoteHome/Projects/ai-memory/.venv/bin/python $remoteHome/.local/share/ai-memory/current/scripts/issue_ui_ticket.py --profile $Profile" | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Could not obtain a browser session.' }
$ticket=($raw | ConvertFrom-Json).ticket
$url="$base/tui#ticket=$ticket"
if ($NoBrowser) { Write-Output $url } else { Start-Process $url; Write-Output "Opened Ghostshell terminal ($Profile) at $base/tui" }
Write-Host "The owned SSH tunnel runs in the background. Close it with scripts/close-terminal.ps1 -RemoteHost $RemoteHost -LocalPort $LocalPort."
