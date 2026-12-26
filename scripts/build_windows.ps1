# Build standalone Windows portable EXE for MyPC Remote (AGY Edition)
# Developed by PRxVoidBorn
$ErrorActionPreference = 'Stop'
$proj = Split-Path -Parent $PSScriptRoot
Set-Location $proj

$py = Join-Path $proj '.venv\Scripts\python.exe'
$dist = Join-Path $proj 'release-output'
$work = Join-Path $proj 'build-win'
$staging = Join-Path $dist 'MyPC-Remote-AGY-staging'
$final = Join-Path $dist 'MyPC-Remote-AGY'

New-Item -ItemType Directory -Force -Path $dist | Out-Null
if (Test-Path $work) { Remove-Item $work -Recurse -Force }
if (Test-Path $staging) { Remove-Item $staging -Recurse -Force }

Write-Output 'Building MyPC-Remote-AGY.exe with PyInstaller...'
& $py -m PyInstaller `
  --noconfirm `
  --clean `
  --onedir `
  --windowed `
  --name 'MyPC-Remote-AGY' `
  --distpath $staging `
  --workpath $work `
  --add-data 'web;web' `
  --hidden-import 'aiohttp' `
  --hidden-import 'cryptography' `
  --hidden-import 'PIL.ImageTk' `
  --hidden-import 'qrcode' `
  --hidden-import 'mss' `
  --hidden-import 'psutil' `
  main.py

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with code $LASTEXITCODE" }

$builtExe = Join-Path $staging 'MyPC-Remote-AGY\MyPC-Remote-AGY.exe'
if (-not (Test-Path $builtExe)) { throw "Expected EXE not found: $builtExe" }

Write-Output 'Running offline --smoke verification on staged EXE...'
$p = Start-Process -FilePath $builtExe -ArgumentList '--smoke' -PassThru -Wait
if ($p.ExitCode -ne 0) { throw "Staged EXE smoke test failed with code $($p.ExitCode)" }

if (Test-Path $final) { Remove-Item $final -Recurse -Force }
Move-Item (Join-Path $staging 'MyPC-Remote-AGY') $final
Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue

Write-Output "DONE: $final\MyPC-Remote-AGY.exe"
