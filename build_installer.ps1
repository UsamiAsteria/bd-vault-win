param(
    [string]$Version = "1.0.0",
    [switch]$SkipPyInstaller
)

$ErrorActionPreference = 'Stop'
$RootDir    = Split-Path -Parent $MyInvocation.MyCommand.Path
$DistAppDir = Join-Path $RootDir 'dist\BD-VAULT'
$ReleaseDir = Join-Path $RootDir 'dist\release'
$IssPath    = Join-Path $RootDir 'installer\bdvault.iss'
$IslPath    = Join-Path $RootDir 'installer\ChineseSimplified.isl'

function Ensure-Utf8Bom([string]$FilePath) {
    $bytes = [System.IO.File]::ReadAllBytes($FilePath)
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        return
    }
    $text = [System.Text.Encoding]::UTF8.GetString($bytes)
    $utf8Bom = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText($FilePath, $text, $utf8Bom)
}

function Resolve-Iscc {
    $found = @(
        $env:ISCC_EXE,
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    if ($found) { return [string]$found }
    $cmd = Get-Command ISCC -ErrorAction SilentlyContinue
    if ($cmd) { return [string]$cmd.Source }
    throw "Inno Setup 6 (ISCC.exe) not found. Install via: winget install JRSoftware.InnoSetup"
}

if (-not $SkipPyInstaller -or -not (Test-Path "$DistAppDir\BD-VAULT.exe")) {
    & (Join-Path $RootDir 'build_exe.ps1')
}

New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
Get-ChildItem -Path $ReleaseDir -File -ErrorAction SilentlyContinue | Remove-Item -Force

Ensure-Utf8Bom $IssPath
Ensure-Utf8Bom $IslPath

$IsccExe = Resolve-Iscc
Write-Host "`n=== Compiling Windows Setup Installer (Inno Setup) ===" -ForegroundColor Cyan
& $IsccExe "/DMyAppVersion=$Version" $IssPath
if ($LASTEXITCODE -ne 0) { throw "ISCC compilation failed with exit code $LASTEXITCODE" }

Write-Host "`n=== Building Portable ZIP Edition ===" -ForegroundColor Cyan
$PortableStage = Join-Path $RootDir "build\portable_stage\BD-VAULT"
if (Test-Path (Split-Path -Parent $PortableStage)) { Remove-Item (Split-Path -Parent $PortableStage) -Recurse -Force }
New-Item -ItemType Directory -Path (Split-Path -Parent $PortableStage) -Force | Out-Null
Copy-Item -Path $DistAppDir -Destination $PortableStage -Recurse -Force
Copy-Item -Path (Join-Path $RootDir 'README.md') -Destination (Join-Path $PortableStage 'README.md') -Force
Set-Content -Path (Join-Path $PortableStage 'portable.flag') -Value "BD-VAULT Portable Mode`r`n" -Encoding UTF8

$ZipOut = Join-Path $ReleaseDir "BD-VAULT-Portable-v$Version-win64.zip"
Compress-Archive -Path $PortableStage -DestinationPath $ZipOut -CompressionLevel Optimal -Force
Remove-Item (Split-Path -Parent $PortableStage) -Recurse -Force

$SumLines = @()
Get-ChildItem -Path $ReleaseDir -File | Where-Object { $_.Name -ne 'SHA256SUMS.txt' } | Sort-Object Name | ForEach-Object {
    $hash = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumLines += "$hash  $($_.Name)"
}
Set-Content -Path (Join-Path $ReleaseDir 'SHA256SUMS.txt') -Value $SumLines -Encoding ASCII

Write-Host "`n=== Release Artifacts Ready in $ReleaseDir ===" -ForegroundColor Green
Get-ChildItem -Path $ReleaseDir -File | Select-Object Name, @{N='SizeMB';E={[math]::Round($_.Length/1MB,2)}} | Format-Table -AutoSize
