param(
    [string]$SshTarget,
    [switch]$Uninstall,
    [int]$IntervalMinutes = 5
)

$ErrorActionPreference = "Stop"
$TaskName = "Tactician TFT Academy Sync"
$InstallDir = Join-Path $env:LOCALAPPDATA "Tactician\Sync"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item $InstallDir -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Tactician sync uninstalled. The source database was not changed."
    exit 0
}
if (-not $SshTarget) { throw "-SshTarget is required" }
if ($IntervalMinutes -lt 1) { throw "-IntervalMinutes must be at least 1" }

$Python = (Get-Command python.exe -ErrorAction Stop).Source
$SourceScript = Join-Path (Split-Path $PSScriptRoot -Parent) "scripts\sync_tft_academy_windows.py"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$InstalledScript = Join-Path $InstallDir "sync_tft_academy_windows.py"
Copy-Item $SourceScript $InstalledScript -Force

$Action = New-ScheduledTaskAction -Execute $Python -Argument (
    '"{0}" --ssh-target "{1}"' -f $InstalledScript, $SshTarget
)
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 4)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Settings $Settings -Description "Private TFT Academy snapshot sync to Tactician" `
    -Force | Out-Null
Write-Host "Tactician sync installed; it will run automatically while this user is logged in."
