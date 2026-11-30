param([string]$RemoteHost='ghostshell-memory',[int]$LocalPort=18765)
$ErrorActionPreference='Stop'
if ($RemoteHost -notmatch '^[A-Za-z0-9_.@-]+$' -or $LocalPort -lt 1024 -or $LocalPort -gt 65535) { throw 'Invalid alias or port.' }
$state=Join-Path $env:LOCALAPPDATA "PortableAIMemory\terminal\tunnel-$RemoteHost-$LocalPort.json"
if (-not (Test-Path -LiteralPath $state)) { Write-Output 'No recorded tunnel.'; return }
$saved=Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
$processInfo=Get-CimInstance Win32_Process -Filter "ProcessId=$($saved.pid)" -ErrorAction SilentlyContinue
if ($processInfo) {
    if ($processInfo.Name -ne 'ssh.exe' -or -not $processInfo.CommandLine.Contains("127.0.0.1:${LocalPort}:127.0.0.1:8765") -or -not $processInfo.CommandLine.Contains($RemoteHost)) { throw 'PID does not match the recorded tunnel; preserved it.' }
    Stop-Process -Id $saved.pid
}
Remove-Item -LiteralPath $state
Write-Output 'Closed the owned SSH tunnel.'
