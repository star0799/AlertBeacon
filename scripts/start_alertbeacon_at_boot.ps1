param(
    [Parameter(Mandatory = $true)]
    [string]$UserProfilePath
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root "logs"
$logPath = Join-Path $logDir "autostart.log"
$runAll = Join-Path $root "run_all.bat"

New-Item -ItemType Directory -Path $logDir -Force | Out-Null

$env:USERPROFILE = $UserProfilePath
$env:LOCALAPPDATA = Join-Path $UserProfilePath "AppData\Local"
$env:APPDATA = Join-Path $UserProfilePath "AppData\Roaming"

Add-Content -LiteralPath $logPath -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Scheduled startup invoked."

try {
    Push-Location $root
    & $runAll *>> $logPath
    $exitCode = $LASTEXITCODE
} catch {
    Add-Content -LiteralPath $logPath -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Startup failed: $($_.Exception.Message)"
    $exitCode = 1
} finally {
    Pop-Location
}

Add-Content -LiteralPath $logPath -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Scheduled startup exited with code $exitCode."
exit $exitCode
