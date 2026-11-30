<#
.SYNOPSIS
Tests and deploys local source as an immutable Ghostshell release.
.EXAMPLE
.\scripts\deploy-remote.ps1 -RemoteHost ghostshell-memory
#>
param(
    [string]$RemoteHost = $env:AI_MEMORY_SSH_HOST,
    [string]$RemoteDir = $env:AI_MEMORY_REMOTE_DIR,
    [string]$DataRoot,
    [string]$Prefix,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
if (-not $RemoteHost -or $RemoteHost -notmatch '^[A-Za-z0-9_.@-]+$') { throw 'Specify a valid -RemoteHost SSH alias.' }
$repo = Split-Path -Parent $PSScriptRoot
$remoteHome = (& ssh -o BatchMode=yes $RemoteHost pwd | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw 'SSH preflight failed.' }
if (-not $RemoteDir) { $RemoteDir = "$remoteHome/Projects/ai-memory" }
if (-not $DataRoot) { $DataRoot = "$remoteHome/memory-home" }
if (-not $Prefix) { $Prefix = "$remoteHome/.local/share/ai-memory" }
foreach ($path in @($remoteHome, $RemoteDir, $DataRoot, $Prefix)) {
    if ($path -notmatch '^/[A-Za-z0-9_./-]+$' -or $path -match '(^|/)\.\.(/|$)') { throw 'Host paths must be simple absolute paths.' }
}
$nonce = [guid]::NewGuid().ToString('N')
$bundle = Join-Path ([IO.Path]::GetTempPath()) "ai-memory-release-$nonce.tgz"
$remoteBundle = "/tmp/ai-memory-release-$nonce.tgz"
$remoteInstaller = "/tmp/ai-memory-installer-$nonce.py"
try {
    & tar.exe -czf $bundle --exclude=__pycache__ --exclude='*.pyc' --exclude='*.local.ps1' --exclude='*.token' --exclude='*.env' --exclude='*.key' --exclude='*.pem' -C $repo src schemas bootstrap tests scripts skills docs pyproject.toml README.md AI-Memory-System-Design.md
    if ($LASTEXITCODE -ne 0) { throw 'Release packaging failed.' }
    $sha = (Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash.ToLowerInvariant()
    & scp -q -o BatchMode=yes $bundle "${RemoteHost}:$remoteBundle"
    if ($LASTEXITCODE -ne 0) { throw 'Bundle upload failed.' }
    & scp -q -o BatchMode=yes (Join-Path $PSScriptRoot 'deploy_host.py') "${RemoteHost}:$remoteInstaller"
    if ($LASTEXITCODE -ne 0) { throw 'Installer upload failed.' }
    $command = "$RemoteDir/.venv/bin/python $remoteInstaller --bundle $remoteBundle --sha256 $sha --python $RemoteDir/.venv/bin/python --prefix $Prefix --data-root $DataRoot"
    if ($CheckOnly) { $command += ' --check-only' }
    $raw = (& ssh -o BatchMode=yes $RemoteHost $command | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Remote tests or deployment failed. Inspect the error above; previous source was preserved.' }
    $result = $raw | ConvertFrom-Json
    if (-not $CheckOnly) {
        $backups = Join-Path $env:LOCALAPPDATA 'PortableAIMemory\backups'
        New-Item -ItemType Directory -Path $backups -Force | Out-Null
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        & icacls.exe $backups /inheritance:r /grant:r "${identity}:(OI)(CI)F" 'SYSTEM:(OI)(CI)F' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not restrict local backup ACLs.' }
        $filename = Split-Path -Leaf $result.backup
        if ($filename -notmatch '^memory-[A-Za-z0-9]+\.tar\.gz$') { throw 'Unexpected backup filename.' }
        $copied = Join-Path $backups $filename
        & scp -q -o BatchMode=yes "${RemoteHost}:$($result.backup)" $copied
        if ($LASTEXITCODE -ne 0) { throw 'Service deployed, but off-host backup copy failed.' }
        if ((Get-FileHash -LiteralPath $copied -Algorithm SHA256).Hash.ToLowerInvariant() -ne $result.backup_sha256) { throw 'Off-host backup hash mismatch.' }
        $result | Add-Member -NotePropertyName windows_backup -NotePropertyValue $copied
    }
    $out = Join-Path $repo 'outputs'
    New-Item -ItemType Directory -Path $out -Force | Out-Null
    $result | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $out "deployment-$nonce.json") -Encoding utf8
    $result | ConvertTo-Json -Depth 12
} finally {
    if (Test-Path -LiteralPath $bundle) { Remove-Item -LiteralPath $bundle }
    & ssh -o BatchMode=yes $RemoteHost "rm -f $remoteBundle $remoteInstaller" 2>$null
}
