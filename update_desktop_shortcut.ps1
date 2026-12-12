$ErrorActionPreference = 'Stop'

$projectDir = (Resolve-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
$pythonw    = Join-Path $projectDir '.venv\Scripts\pythonw.exe'
$entryPyw   = Join-Path $projectDir 'AirPlay.pyw'
$iconPath   = Join-Path $projectDir 'bin\uxplay\icon.ico'

if (-not (Test-Path -LiteralPath $pythonw)) {
    $sysPythonw = Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
    if ($sysPythonw) {
        $pythonw = $sysPythonw
    } else {
        throw "pythonw.exe not found: $pythonw (create .venv or install Python 3.11+ first)"
    }
}
if (-not (Test-Path -LiteralPath $entryPyw)) { throw "AirPlay.pyw not found: $entryPyw" }

$activeDesktop = [Environment]::GetFolderPath('Desktop')
if ([string]::IsNullOrWhiteSpace($activeDesktop) -or -not (Test-Path -LiteralPath $activeDesktop)) {
    throw "Could not resolve active Windows Desktop folder: '$activeDesktop'"
}
$activeDesktopNorm = [System.IO.Path]::GetFullPath($activeDesktop).TrimEnd('\')
$shortcutPath      = Join-Path $activeDesktopNorm 'AirPlay.lnk'

$ws = New-Object -ComObject WScript.Shell

function Set-AirPlayShortcut {
    param([string]$Path)
    $lnk = $ws.CreateShortcut($Path)
    $lnk.TargetPath       = $pythonw
    $lnk.Arguments        = '"AirPlay.pyw"'
    $lnk.WorkingDirectory = $projectDir
    $lnk.Description      = 'AirPlay'
    if (Test-Path -LiteralPath $iconPath) {
        $lnk.IconLocation = "$iconPath,0"
    }
    $lnk.Save()
}

# 1. Create / update the shortcut on the real active Windows Desktop
Set-AirPlayShortcut -Path $shortcutPath

# Remove any temporary VBS desktop launcher now that the native icon shortcut exists
$vbsDesktop = Join-Path $activeDesktopNorm 'PC AirPlay Studio.vbs'
if (Test-Path -LiteralPath $vbsDesktop) {
    Remove-Item -LiteralPath $vbsDesktop -Force -ErrorAction SilentlyContinue
}

# 1b. Create / update the Start Menu shortcut so Windows Search finds AirPlay
$startPrograms = [Environment]::GetFolderPath('Programs')
$startShortcut = $null
if (-not [string]::IsNullOrWhiteSpace($startPrograms) -and (Test-Path -LiteralPath $startPrograms)) {
    $oldStartShortcut = Join-Path $startPrograms 'PC AirPlay Studio.lnk'
    if (Test-Path -LiteralPath $oldStartShortcut) {
        Remove-Item -LiteralPath $oldStartShortcut -Force -ErrorAction SilentlyContinue
    }
    $startShortcut = Join-Path $startPrograms 'AirPlay.lnk'
    Set-AirPlayShortcut -Path $startShortcut
}

# 2. Check alternate Desktop locations for stale AirPlay.lnk wrappers pointing to Launch AirPlay.bat
$candidateDirs = @(
    (Join-Path $env:USERPROFILE 'OneDrive\Bureau'),
    (Join-Path $env:USERPROFILE 'OneDrive\Desktop'),
    (Join-Path $env:USERPROFILE 'Desktop')
)

$cleanedOrUpdated = @()
foreach ($dir in $candidateDirs) {
    if (-not (Test-Path -LiteralPath $dir)) { continue }
    $normDir = [System.IO.Path]::GetFullPath($dir).TrimEnd('\')
    if ($normDir.Equals($activeDesktopNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        continue
    }
    $altShortcut = Join-Path $normDir 'AirPlay.lnk'
    if (Test-Path -LiteralPath $altShortcut) {
        $existing = $ws.CreateShortcut($altShortcut)
        $oldTarget = [string]$existing.TargetPath
        if ($oldTarget -match 'Launch AirPlay\.bat$' -or $oldTarget -match '\.bat$' -or $oldTarget -match 'ios-airplay-receiver') {
            Set-AirPlayShortcut -Path $altShortcut
            $cleanedOrUpdated += "$altShortcut (updated from '$oldTarget')"
        }
    }
}

# 3. Verify the active Desktop shortcut properties
$verify = $ws.CreateShortcut($shortcutPath)
$okTarget  = ([System.IO.Path]::GetFullPath($verify.TargetPath) -ieq [System.IO.Path]::GetFullPath($pythonw))
$okArgs    = ($verify.Arguments -eq '"AirPlay.pyw"')
$okWorkDir = ([System.IO.Path]::GetFullPath($verify.WorkingDirectory).TrimEnd('\') -ieq $projectDir.TrimEnd('\'))
$okIcon    = (-not (Test-Path -LiteralPath $iconPath)) -or ($verify.IconLocation -ieq "$iconPath,0")

if (-not ($okTarget -and $okArgs -and $okWorkDir -and $okIcon)) {
    throw "Shortcut verification failed for $shortcutPath (Target='$($verify.TargetPath)', Args='$($verify.Arguments)', WorkDir='$($verify.WorkingDirectory)', Icon='$($verify.IconLocation)')"
}

Write-Host "Active Desktop:  $activeDesktopNorm"
Write-Host "Shortcut OK:     $shortcutPath"
Write-Host "  Target:        $($verify.TargetPath)"
Write-Host "  Arguments:     $($verify.Arguments)"
Write-Host "  WorkingDir:    $($verify.WorkingDirectory)"
Write-Host "  IconLocation:  $($verify.IconLocation)"
if ($startShortcut) {
    Write-Host "Start Menu OK:   $startShortcut"
}
if ($cleanedOrUpdated.Count -gt 0) {
    Write-Host "Updated alternate shortcut(s):"
    foreach ($item in $cleanedOrUpdated) {
        Write-Host "  - $item"
    }
}
