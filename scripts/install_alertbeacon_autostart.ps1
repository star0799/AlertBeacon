param(
    [switch]$SkipElevation
)

$ErrorActionPreference = "Stop"

$taskName = "AlertBeacon Auto Start"
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot "start_alertbeacon_at_boot.ps1"
$statusPath = Join-Path $root "logs\autostart_install_status.json"
$currentProfile = [Environment]::GetFolderPath("UserProfile")

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdministrator)) {
    if ($SkipElevation) {
        throw "Administrator privileges are required to register an at-startup SYSTEM task."
    }

    $arguments = @(
        "-NoProfile"
        "-ExecutionPolicy", "Bypass"
        "-File", ('"{0}"' -f $PSCommandPath)
        "-SkipElevation"
    )
    Start-Process -FilePath "powershell.exe" -ArgumentList $arguments -Verb RunAs
    return
}

New-Item -ItemType Directory -Path (Split-Path -Parent $statusPath) -Force | Out-Null

try {
    $actionArguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -UserProfilePath "{1}"' -f $runner, $currentProfile
    $action = New-ScheduledTaskAction `
        -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
        -Argument $actionArguments `
        -WorkingDirectory $root

    $trigger = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = "PT30S"

    $principal = New-ScheduledTaskPrincipal `
        -UserId "SYSTEM" `
        -LogonType ServiceAccount `
        -RunLevel Highest

    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit (New-TimeSpan -Hours 0)

    Register-ScheduledTask `
        -TaskName $taskName `
        -Action $action `
        -Trigger $trigger `
        -Principal $principal `
        -Settings $settings `
        -Description "Start AlertBeacon services automatically after Windows starts." `
        -Force | Out-Null

    $status = [ordered]@{
        installed_at = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        ok = $true
        task_name = $taskName
        run_as = "SYSTEM"
        trigger = "At startup, delayed 30 seconds"
    }
} catch {
    $status = [ordered]@{
        installed_at = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        ok = $false
        task_name = $taskName
        error = $_.Exception.Message
    }
    $status | ConvertTo-Json | Set-Content -LiteralPath $statusPath -Encoding UTF8
    throw
}

$status | ConvertTo-Json | Set-Content -LiteralPath $statusPath -Encoding UTF8
Write-Host "AlertBeacon startup task installed successfully."
