$ErrorActionPreference = 'Stop'
$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppDir  = Join-Path $RootDir 'app'
$DistDir = Join-Path $RootDir 'dist'
$WorkDir = Join-Path $RootDir 'build'

Write-Host "=== Building BD-VAULT Native Windows App (Edge WebView2) ===" -ForegroundColor Cyan

python -m py_compile "$AppDir\launcher.py" "$AppDir\server.py" "$AppDir\engine.py" "$AppDir\win_platform.py" "$AppDir\win_burner.py" "$AppDir\cli.py"

if (Test-Path $DistDir) { Remove-Item $DistDir -Recurse -Force }
if (Test-Path $WorkDir) { Remove-Item $WorkDir -Recurse -Force }

python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --noconsole `
    --name BD-VAULT `
    --icon "$AppDir\bdvault.ico" `
    --distpath $DistDir `
    --workpath $WorkDir `
    --specpath $WorkDir `
    --paths $AppDir `
    --add-data "$AppDir\static;static" `
    --add-data "$AppDir\bdvault.ico;." `
    --collect-all webview `
    --collect-all pythonnet `
    --collect-all clr_loader `
    --hidden-import server `
    --hidden-import engine `
    --hidden-import win_platform `
    --hidden-import win_burner `
    "$AppDir\launcher.py"

$TargetOut = Join-Path $DistDir 'BD-VAULT'
Copy-Item "$AppDir\bdvault.ico" -Destination "$TargetOut\bdvault.ico" -Force
foreach ($sub in @('tools', 'capsule')) {
    $src = Join-Path $RootDir $sub
    if (Test-Path $src) {
        Copy-Item $src -Destination (Join-Path $TargetOut $sub) -Recurse -Force
    }
}

Write-Host "`nBuild succeeded: $TargetOut\BD-VAULT.exe" -ForegroundColor Green
