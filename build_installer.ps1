$ErrorActionPreference = 'Stop'

$projectDir = (Resolve-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)).Path
$srcFile    = Join-Path $projectDir 'installer\SetupBootstrapper.cs'
$manifest   = Join-Path $projectDir 'installer\app.manifest'
$iconPath   = Join-Path $projectDir 'bin\uxplay\icon.ico'
$distDir    = Join-Path $projectDir 'dist'
$outExe     = Join-Path $distDir 'PC-AirPlay-Studio-Setup.exe'

if (-not (Test-Path -LiteralPath $srcFile)) {
    throw "Installer source not found: $srcFile"
}

$cscCandidates = @(
    'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe',
    'C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe'
)
$csc = $cscCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $csc) {
    throw '.NET Framework 4.x csc.exe was not found on this machine.'
}

New-Item -ItemType Directory -Path $distDir -Force | Out-Null

$argsList = @(
    '/nologo',
    '/target:winexe',
    '/optimize+',
    '/platform:anycpu',
    "/out:$outExe",
    '/r:System.dll',
    '/r:System.Drawing.dll',
    '/r:System.Windows.Forms.dll',
    '/r:System.IO.Compression.dll',
    '/r:System.IO.Compression.FileSystem.dll',
    '/r:System.ServiceProcess.dll'
)

if (Test-Path -LiteralPath $manifest) {
    $argsList += "/win32manifest:$manifest"
}
if (Test-Path -LiteralPath $iconPath) {
    $argsList += "/win32icon:$iconPath"
}
$argsList += $srcFile

Write-Host "Compiling $outExe using $csc ..."
& $csc @argsList
if ($LASTEXITCODE -ne 0) {
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

$sizeKb = [Math]::Round(((Get-Item -LiteralPath $outExe).Length / 1KB), 1)
Write-Host "Built successfully: $outExe ($sizeKb KB)"
