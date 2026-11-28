#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string] $Runtime,
    [Parameter(Mandatory)] [string] $SourceBundle,
    [Parameter(Mandatory)] [string] $SourceCommit,
    [Parameter(Mandatory)] [string] $AppVersion,
    [Parameter(Mandatory)] [string] $App,
    [Parameter(Mandatory)] [string] $Upstream,
    [Parameter(Mandatory)] [string] $NativeCommit,
    [Parameter(Mandatory)] [string] $GenerationCommit,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $Environment,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $Dependencies,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $NativeBinaries,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $NativeAssets,
    [Parameter(Mandatory)] [System.Collections.IDictionary] $FontAssets,
    [System.Collections.IDictionary] $ExVerification,
    [System.Collections.IDictionary] $ExCoreBuild,
    [System.Collections.IDictionary] $ExAvx2Verification
)

$ErrorActionPreference = 'Stop'
$native = '_internal/native/egaroucid_bridge/build'
$site = $Environment.site
$recipe = Join-Path $SourceBundle 'packaging'
$notice = Join-Path $Runtime 'licenses'
[IO.Directory]::CreateDirectory($recipe) | Out-Null
[IO.Directory]::CreateDirectory($notice) | Out-Null
foreach ($name in @('build-windows.ps1', 'package-windows.ps1')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $recipe
}

$docs = Join-Path $App 'docs'
Copy-Item -LiteralPath (Join-Path $docs 'WINDOWS_README.md') -Destination (Join-Path $Runtime 'README.md')
Copy-Item -LiteralPath (Join-Path $docs 'WINDOWS_DISTRIBUTION.md') -Destination $recipe
$licenses = @{
    'ReversiEX-MIT.txt' = Join-Path $App 'LICENSE'
    'Egaroucid-GPL-3.txt' = Join-Path $Upstream 'LICENSE'
    'yu-roguelike-MIT.txt' = Join-Path $App 'vendor/yu_roguelike_generation/LICENSE'
    'BIZUDPGothic-OFL.txt' = Join-Path $App 'assets/fonts/OFL.txt'
    'CPython.txt' = Join-Path $Environment.base 'LICENSE.txt'
    'pygame-ce-LGPL.txt' = Join-Path $site 'pygame/docs/generated/LGPL.txt'
    'MiniRacer.txt' = Join-Path $site 'mini_racer-0.14.1.dist-info/licenses/LICENSE'
    'MiniRacer-AUTHORS.md' = Join-Path $site 'mini_racer-0.14.1.dist-info/licenses/AUTHORS.md'
    'PyInstaller.txt' = Join-Path $site 'pyinstaller-6.22.3.dist-info/licenses/COPYING.txt'
    'Runtime-third-party.txt' = Join-Path $docs 'WINDOWS_RUNTIME_NOTICES.txt'
}
foreach ($name in $licenses.Keys) {
    Copy-Item -LiteralPath $licenses[$name] -Destination (Join-Path $notice $name)
}

$packageInputs = [ordered]@{
    '_internal/python313.dll' = Join-Path $Environment.base 'python313.dll'
    '_internal/vcruntime140.dll' = Join-Path $Environment.base 'vcruntime140.dll'
    '_internal/vcruntime140_1.dll' = Join-Path $Environment.base 'vcruntime140_1.dll'
    '_internal/py_mini_racer/mini_racer.dll' = Join-Path $site 'py_mini_racer/mini_racer.dll'
    '_internal/py_mini_racer/icudtl.dat' = Join-Path $site 'py_mini_racer/icudtl.dat'
    '_internal/native/egaroucid_bridge/asset-lock.json' = Join-Path $App 'native/egaroucid_bridge/asset-lock.json'
    '_internal/assets/fonts/asset-lock.json' = Join-Path $App 'assets/fonts/asset-lock.json'
}
$expected = [ordered]@{}
foreach ($path in $packageInputs.Keys) {
    $expected[$path] = (Get-FileHash -Algorithm SHA256 -LiteralPath $packageInputs[$path]).Hash
}
foreach ($name in $NativeBinaries.Keys) { $expected["$native/$name"] = $NativeBinaries[$name] }
foreach ($name in $NativeAssets.Keys) { $expected["$native/$name"] = $NativeAssets[$name] }
foreach ($name in $FontAssets.Keys) { $expected["_internal/assets/fonts/$name"] = $FontAssets[$name].sha256 }
if ($null -ne $ExCoreBuild) {
    $expected["_internal/$($ExCoreBuild.binary)"] = $ExCoreBuild.binary_sha256
    foreach ($variant in $ExCoreBuild.variants.Values) {
        $expected["_internal/$($variant.binary)"] = $variant.binary_sha256
    }
    foreach ($source in $ExCoreBuild.sources.Keys) {
        $digest = (Get-FileHash -LiteralPath (Join-Path $App $source) -Algorithm SHA256).Hash
        if ($digest -ne $ExCoreBuild.sources[$source]) { throw "EX core input changed: $source." }
    }
}

$generation = 'vendor/yu_roguelike_generation'
$pack = Join-Path $App $generation
$packFiles = @(Get-ChildItem -LiteralPath $pack -Recurse -File -Force)
foreach ($file in $packFiles) {
    $relative = [IO.Path]::GetRelativePath($pack, $file.FullName).Replace('\', '/')
    $expected["_internal/$generation/$relative"] = (Get-FileHash -LiteralPath $file.FullName).Hash
}
foreach ($path in $expected.Keys) {
    $actual = (Get-FileHash -LiteralPath (Join-Path $Runtime $path)).Hash
    if ($actual -ne $expected[$path]) { throw "Frozen bundle changed $path." }
}

$nativeFiles = (Get-ChildItem -LiteralPath (Join-Path $Runtime $native) -Recurse -File -Force).Count
if ($nativeFiles -ne ($NativeBinaries.Count + $NativeAssets.Count)) {
    throw 'The bundle contains unexpected native files.'
}

# Current Windows provides the UCRT and API sets. PyInstaller may otherwise
# pick up the build machine's private copies from the Windows directory.
Get-ChildItem -LiteralPath (Join-Path $Runtime '_internal') -File |
    Where-Object { $_.Name -like 'api-ms-win-*.dll' -or $_.Name -ieq 'ucrtbase.dll' } |
    ForEach-Object { Remove-Item -LiteralPath $_.FullName }
$unusedFont = Join-Path $Runtime '_internal/pygame/freesansbold.ttf'
if (Test-Path -LiteralPath $unusedFont) { Remove-Item -LiteralPath $unusedFont }

Move-Item -LiteralPath $SourceBundle -Destination (Join-Path $Runtime 'sources')
$variant = 'generic'
$zipName = "ReversiEX-v$AppVersion-windows-x64-generic.zip"
if ($NativeBinaries.Contains('egaroucid-bridge-avx2.exe')) {
    $variant = 'auto'
    $zipName = "ReversiEX-v$AppVersion-windows-x64.zip"
}
$manifest = [ordered]@{
    schema = 2
    app_version = $AppVersion
    app_commit = $SourceCommit
    distribution = $variant
    release_archive = $zipName
    authenticode = 'unsigned'
    source_archive_exclusions = @('tools/japanese-writing-toolkit')
    egaroucid_commit = $NativeCommit
    egaroucid_binaries = @($NativeBinaries.Keys)
    yu_roguelike_commit = $GenerationCommit
    windows_machine = 'AMD64'
    python = $Environment.python
    dependencies = $Dependencies
    files = [ordered]@{}
}
if ($null -ne $ExVerification) { $manifest.ex_verification = $ExVerification }
if ($null -ne $ExCoreBuild) { $manifest.ex_core = $ExCoreBuild }
if ($null -ne $ExAvx2Verification) { $manifest.ex_avx2_verification = $ExAvx2Verification }
foreach ($file in Get-ChildItem -LiteralPath $Runtime -Recurse -File -Force | Sort-Object FullName) {
    $relative = [IO.Path]::GetRelativePath($Runtime, $file.FullName).Replace('\', '/')
    $manifest.files[$relative] = (Get-FileHash -LiteralPath $file.FullName).Hash.ToLowerInvariant()
}
$manifest | ConvertTo-Json -Depth 16 | Set-Content -Encoding utf8 -LiteralPath (Join-Path $Runtime 'package-manifest.json')

$output = Split-Path -Parent $Runtime
[IO.Compression.ZipFile]::CreateFromDirectory($Runtime, (Join-Path $output $zipName),
    [IO.Compression.CompressionLevel]::Optimal, $true)
@($zipName, 'ReversiEX/ReversiEX.exe', 'ReversiEX/package-manifest.json') | ForEach-Object {
    $hash = (Get-FileHash -LiteralPath (Join-Path $output $_)).Hash.ToLowerInvariant()
    "$hash  $_"
} | Set-Content -Encoding ascii -LiteralPath (Join-Path $output 'SHA256SUMS.txt')
