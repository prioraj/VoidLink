# Build standalone signed Android APK for MyPC Remote (AGY Edition)
# Pure project-local toolchain: OpenJDK 17 + Android build-tools 34 + ZXing core
# No Gradle overhead, zero global installs.
# Developed by PRxVoidBorn
$ErrorActionPreference = 'Stop'
$proj = Split-Path -Parent $PSScriptRoot
$ab = Join-Path $proj '.android-build'
$jdk = Join-Path $ab 'jdk'
$sdk = Join-Path $ab 'sdk'
$bt = Join-Path $sdk 'build-tools\34.0.0'
$platformJar = Join-Path $sdk 'platforms\android-34\android.jar'
$zxingJar = Join-Path $ab 'libs\zxing-core-3.5.3.jar'
$srcRoot = Join-Path $proj 'android\app\src\main'
$build = Join-Path $ab 'build-apk'
$dist = Join-Path $proj 'release-output'
$keystore = Join-Path $ab 'signing\mypc-agy-release.jks'

$env:JAVA_HOME = $jdk
$env:ANDROID_HOME = $sdk
$env:PATH = "$jdk\bin;$bt;$env:PATH"

if (-not (Test-Path $platformJar)) { throw "Missing android.jar at $platformJar" }
if (-not (Test-Path $zxingJar)) { throw "Missing zxing jar at $zxingJar" }

New-Item -ItemType Directory -Force -Path $dist | Out-Null
if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Force -Path "$build\res", "$build\gen", "$build\classes", "$build\dex" | Out-Null

# Ensure stable project-local signing key (reused across updates so phones update in place!)
$passFile = Join-Path $ab 'signing\keystore.pass'
if (-not (Test-Path $keystore)) {
  Write-Output 'Generating project-local Android signing key...'
  $pass = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })
  Set-Content -LiteralPath $passFile -Value $pass -NoNewline
  & "$jdk\bin\keytool.exe" -genkeypair -v `
    -keystore $keystore -storepass $pass -keypass $pass `
    -alias mypcagy -keyalg RSA -keysize 2048 -validity 10000 `
    -dname "CN=PRxVoidBorn, OU=MyPC Remote AGY, O=PRxVoidBorn, C=US"
}
$ksPass = Get-Content -LiteralPath $passFile -Raw

Write-Output '1/6 Compiling resources with aapt2...'
& "$bt\aapt2.exe" compile --dir "$srcRoot\res" -o "$build\res.zip"
if ($LASTEXITCODE -ne 0) { throw "aapt2 compile failed" }

Write-Output '2/6 Linking APK base & generating R.java...'
& "$bt\aapt2.exe" link `
  -I $platformJar `
  --manifest "$srcRoot\AndroidManifest.xml" `
  --java "$build\gen" `
  --auto-add-overlay `
  -o "$build\base.apk" `
  "$build\res.zip"
if ($LASTEXITCODE -ne 0) { throw "aapt2 link failed" }

Write-Output '3/6 Compiling Java sources...'
$javaFiles = @(
  Get-ChildItem "$srcRoot\java" -Recurse -Filter '*.java' | Select-Object -ExpandProperty FullName
  Get-ChildItem "$build\gen" -Recurse -Filter '*.java' | Select-Object -ExpandProperty FullName
)
& "$jdk\bin\javac.exe" -encoding UTF-8 --release 11 -cp "$platformJar;$zxingJar" -d "$build\classes" $javaFiles
if ($LASTEXITCODE -ne 0) { throw "javac failed" }

Write-Output '4/6 Dexing classes & ZXing with d8...'
$classFiles = Get-ChildItem "$build\classes" -Recurse -Filter '*.class' | Select-Object -ExpandProperty FullName
& "$bt\d8.bat" --release --min-api 28 --lib $platformJar --output "$build\dex" $classFiles $zxingJar
if ($LASTEXITCODE -ne 0) { throw "d8 failed" }

Write-Output '5/6 Packaging & aligning APK...'
Copy-Item "$build\base.apk" "$build\unsigned.apk"
Push-Location "$build\dex"
& "$jdk\bin\jar.exe" -uf "$build\unsigned.apk" classes.dex
Pop-Location
& "$bt\zipalign.exe" -f -p 4 "$build\unsigned.apk" "$build\aligned.apk"
if ($LASTEXITCODE -ne 0) { throw "zipalign failed" }

$finalApk = Join-Path $dist 'MyPC-Remote-AGY.apk'
Write-Output '6/6 Signing & verifying APK...'
& "$bt\apksigner.bat" sign `
  --v2-signing-enabled true `
  --v3-signing-enabled true `
  --ks $keystore `
  --ks-key-alias mypcagy `
  --ks-pass "pass:$ksPass" `
  --key-pass "pass:$ksPass" `
  --out $finalApk `
  "$build\aligned.apk"
if ($LASTEXITCODE -ne 0) { throw "apksigner sign failed" }

& "$bt\apksigner.bat" verify --verbose $finalApk
if ($LASTEXITCODE -ne 0) { throw "apksigner verify failed" }

$sizeKB = [math]::Round((Get-Item $finalApk).Length / 1024, 1)
Write-Output "DONE: $finalApk ($sizeKB KB)"

# Auto-install onto a connected authorized Android phone if adb is available
$adb = Join-Path $sdk 'platform-tools\adb.exe'
if (Test-Path $adb) {
  $prevPref = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $devLines = & $adb devices 2>&1 | Where-Object { $_ -match '\tdevice$' }
  if ($devLines) {
    Write-Output 'Connected phone detected — auto-installing updated APK...'
    & $adb install -r -t $finalApk
    & $adb shell am start -n com.prxvoidborn.mypcremote.agy/.MainActivity | Out-Null
  }
  $ErrorActionPreference = $prevPref
}
