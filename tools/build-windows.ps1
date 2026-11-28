#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string] $UpstreamRoot,
    [Parameter(Mandatory)]
    [string] $GenerationRoot,
    [string] $SourceCommit = 'HEAD',
    [string] $NativeBuildDirectory,
    [string] $OutputDirectory,
    [switch] $IncludeAvx2
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv/Scripts/python.exe'
$nativePath = 'native/egaroucid_bridge'
$dist = Join-Path $repo 'dist'
if (-not $NativeBuildDirectory) { $NativeBuildDirectory = Join-Path $repo "$nativePath/build" }
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $dist 'windows' }
$output = [IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory))
if (-not $output.StartsWith($dist + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'OutputDirectory must be a new directory inside dist/.'
}
if (Test-Path -LiteralPath $output) { throw "Output already exists: $output" }

function Read-Json([string] $Path) {
    Get-Content -Raw -LiteralPath $Path -Encoding utf8 | ConvertFrom-Json -AsHashtable
}

function Get-Sha256([string] $Path) {
    (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Assert-Sha256([string] $Path, [string] $Expected) {
    if ($Expected -notmatch '^[0-9a-f]{64}$' -or (Get-Sha256 $Path) -ne $Expected) {
        throw "SHA-256 mismatch or missing digest: $Path"
    }
}

function Copy-File([string] $From, [string] $To) {
    [IO.Directory]::CreateDirectory((Split-Path -Parent $To)) | Out-Null
    Copy-Item -LiteralPath $From -Destination $To
}

function Resolve-Commit([string] $Root, [string] $Revision) {
    $commit = & git --no-replace-objects -C $Root rev-parse --verify --end-of-options "$Revision^{commit}"
    if ($LASTEXITCODE -ne 0) { throw "Cannot resolve $Revision in $Root" }
    $commit
}

function Export-Source([string] $Root, [string] $Commit, [string] $Zip, [string[]] $Paths) {
    & git --no-replace-objects -C $Root archive '--format=zip' "--output=$Zip" $Commit -- @Paths
    if ($LASTEXITCODE -ne 0) { throw "Could not archive $Commit from $Root" }
}

function Copy-NativeSource([string] $Name, [string] $Expected) {
    $path = Join-Path $app "$nativePath/$Name"
    $destination = Join-Path $bridgeSource $Name
    Copy-File $path $destination
    if ((Get-Sha256 $destination) -ne $Expected) {
        # The snapshot and the checkout used for C++ can have different line endings.
        # Recover only the exact bytes recorded by the native recipe.
        $lf = [IO.File]::ReadAllText($path).Replace("`r`n", "`n")
        [IO.File]::WriteAllText($destination, $lf)
        if ((Get-Sha256 $destination) -ne $Expected) {
            [IO.File]::WriteAllText($destination, $lf.Replace("`n", "`r`n"))
        }
    }
    Assert-Sha256 $destination $Expected
}

$commit = Resolve-Commit $repo $SourceCommit
& git --no-replace-objects -C $repo diff --quiet $commit -- tools/build-windows.ps1
if ($LASTEXITCODE -ne 0) {
    throw 'Run the build recipe from the source commit to be packaged.'
}
$work = Join-Path $repo "build/win-$([guid]::NewGuid().ToString('N').Substring(0,12))"
$publish = Join-Path $work 'publish'
$app = Join-Path $work 'app'
$upstream = Join-Path $work 'upstream'
$runtime = Join-Path $publish 'ReversiEX'
$sourceBundle = Join-Path $work 'sources'
$bridgeSource = Join-Path $sourceBundle 'bridge'
[IO.Directory]::CreateDirectory($bridgeSource) | Out-Null
[IO.Directory]::CreateDirectory($publish) | Out-Null
$appZip = Join-Path $sourceBundle 'reversi-ex.zip'
Export-Source $repo $commit $appZip @('.', ':(exclude)tools/japanese-writing-toolkit')
[IO.Compression.ZipFile]::ExtractToDirectory($appZip, $app)

# The Windows file resource and manifest use the version of the archived app.
$readVersion = @'
import runpy
import sys
import tomllib
from pathlib import Path

root = Path(sys.argv[1])
with (root / "pyproject.toml").open("rb") as config:
    project_version = tomllib.load(config)["project"]["version"]
app_version = runpy.run_path(str(root / "src/reversi_ex/__init__.py")).get("__version__")
if app_version != project_version:
    sys.exit("App version does not match pyproject.toml")
print(app_version)
'@
$appVersion = & $python -I -c $readVersion $app
if ($LASTEXITCODE -ne 0 -or $appVersion -notmatch '^\d{1,5}\.\d{1,5}\.\d{1,5}$') {
    throw 'The source snapshot must specify a matching numeric app and project version.'
}
if ($appVersion.Split('.') | Where-Object { [int] $_ -gt 65535 }) {
    throw 'Windows product version components must fit in 16 bits.'
}
$windowsVersion = ($appVersion -replace '\.', ', ') + ', 0'
$versionResource = Join-Path $work 'version-info.txt'
@"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=($windowsVersion), prodvers=($windowsVersion), mask=0x3f, flags=0,
    OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)
  ),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'yutokure'),
      StringStruct('FileDescription', 'Reversi EX'),
      StringStruct('FileVersion', '$appVersion'),
      StringStruct('InternalName', 'ReversiEX'),
      StringStruct('OriginalFilename', 'ReversiEX.exe'),
      StringStruct('ProductName', 'Reversi EX'),
      StringStruct('ProductVersion', '$appVersion')
    ])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -LiteralPath $versionResource -Encoding utf8

$pygameSource = Join-Path $sourceBundle 'pygame_ce-2.5.8.tar.gz'
Copy-File (Join-Path $repo 'build/dependencies/pygame_ce-2.5.8.tar.gz') $pygameSource
Assert-Sha256 $pygameSource '3c8e69088ead310037972c391306ea58e74d7296b35d1890067749235fd554ba'

$environment = & $python -I -c 'import importlib.metadata as m,json,platform,sys; print(json.dumps({"python":platform.python_version(),"machine":platform.machine(),"base":sys.base_prefix,"site":str(m.distribution("pygame-ce").locate_file("")),"pygame_installed":bool(m.packages_distributions().get("pygame") and "pygame" in m.packages_distributions()["pygame"]),"packages":{d.metadata["Name"].lower():d.version for d in m.distributions()}}))'
if ($LASTEXITCODE -ne 0) { throw 'Install requirements-windows.lock into .venv first.' }
$environment = $environment | ConvertFrom-Json -AsHashtable
if ($environment.python -ne '3.13.7' -or $environment.machine -ne 'AMD64' -or $environment.pygame_installed) {
    throw 'The build requires Windows AMD64 CPython 3.13.7 and pygame-ce without pygame.'
}
$dependencies = [ordered]@{}
foreach ($requirement in Get-Content -LiteralPath (Join-Path $app 'requirements-windows.lock')) {
    if ($requirement -notmatch '^([\w-]+)==([\w.]+)$' -or $environment.packages[$Matches[1]] -ne $Matches[2]) {
        throw "Dependency does not match requirements-windows.lock: $requirement"
    }
    $dependencies[$Matches[1]] = $Matches[2]
}

& node (Join-Path $app 'tools/build-generation-pack.cjs') $GenerationRoot '--check'
if ($LASTEXITCODE -ne 0) { throw 'The generation pack differs from the fixed Node reference.' }
$generationCommit = Resolve-Commit $GenerationRoot 'HEAD'
$generationPack = Join-Path $app 'vendor/yu_roguelike_generation'

$nativeLockPath = Join-Path $app "$nativePath/asset-lock.json"
$nativeLock = Read-Json $nativeLockPath
$nativeBuildManifest = Join-Path $bridgeSource 'build-manifest.json'
Copy-File (Join-Path $NativeBuildDirectory 'build-manifest.json') $nativeBuildManifest
$nativeManifest = Read-Json $nativeBuildManifest
$nativeCommit = $nativeLock.upstream.commit
if ((Resolve-Commit $UpstreamRoot 'HEAD') -ne $nativeCommit -or $nativeManifest.upstream_commit -ne $nativeCommit) {
    throw "Expected upstream and native build at Egaroucid $nativeCommit."
}
if ($nativeManifest.upstream_source_prefix -ne 'egaroucid-upstream/src') {
    throw 'The Egaroucid bridge must be built with the portable source prefix.'
}
$upstreamZip = Join-Path $sourceBundle 'egaroucid-upstream.zip'
Export-Source $UpstreamRoot $nativeCommit $upstreamZip @('LICENSE', 'README.md', 'src/engine', 'src/console')
[IO.Compression.ZipFile]::ExtractToDirectory($upstreamZip, $upstream)

Copy-NativeSource 'bridge.cpp' $nativeManifest.bridge_source_sha256
Copy-NativeSource 'build.ps1' $nativeManifest.bridge_recipe_sha256
Copy-NativeSource 'console_reference.cpp' $nativeManifest.console_adapter_sha256
Copy-File $nativeLockPath (Join-Path $bridgeSource 'asset-lock.json')

$engineSource = Join-Path $upstream 'src/engine'
$patchedEngine = Join-Path $NativeBuildDirectory 'upstream-src/engine'
$engineFiles = @(Get-ChildItem -LiteralPath $engineSource -File -Recurse)
if (@(Get-ChildItem -LiteralPath $patchedEngine -File -Recurse).Count -ne $engineFiles.Count) {
    throw 'The compiled Egaroucid header tree has unexpected files.'
}
foreach ($file in $engineFiles) {
    $relative = [IO.Path]::GetRelativePath($engineSource, $file.FullName)
    $patchedFile = Join-Path $patchedEngine $relative
    $expected = [IO.File]::ReadAllText($file.FullName).Replace("`r`n", "`n")
    if ($relative -eq 'common.hpp') {
        if ([regex]::Matches($expected, 'bool global_searching = true;').Count -ne 1) {
            throw 'The pinned common.hpp does not contain the expected search flag.'
        }
        $expected = $expected.Replace('bool global_searching = true;', 'std::atomic_bool global_searching{true};')
        Assert-Sha256 $patchedFile $nativeManifest.bridge_engine_common_sha256
    }
    if ([IO.File]::ReadAllText($patchedFile).Replace("`r`n", "`n") -cne $expected) {
        throw "Unexpected change to compiled Egaroucid source: $relative"
    }
    Copy-File $patchedFile (Join-Path $bridgeSource "build/upstream-src/engine/$relative")
}

$variants = @('generic')
if ($IncludeAvx2) { $variants += 'avx2' }
$target = "$nativePath/build"
$nativeStage = Join-Path $work 'native'
$buildArgs = @(
    '--name', 'ReversiEX', '--onedir', '--windowed', '--noupx'
    '--version-file', $versionResource
    '--paths', (Join-Path $app 'src')
    '--specpath', $work
    '--workpath', (Join-Path $work 'pyinstaller')
    '--distpath', $publish
    '--collect-binaries', 'py_mini_racer'
    '--collect-data', 'py_mini_racer'
    '--add-data', "${generationPack}:vendor/yu_roguelike_generation"
    '--add-data', "${nativeLockPath}:$nativePath"
)
$exCoreBuild = $null
$exCorePath = 'native/ex_core'
$exCoreSource = "$exCorePath/ex_core.cpp"
if (Test-Path -LiteralPath (Join-Path $app $exCoreSource)) {
    $exCoreTarget = & g++ -dumpmachine
    if ($LASTEXITCODE -ne 0 -or $exCoreTarget -ne 'x86_64-w64-mingw32') {
        throw 'Building the EX core requires the x86-64 MinGW-w64 compiler.'
    }
    $exCoreCompiler = & g++ --version | Select-Object -First 1
    if ($LASTEXITCODE -ne 0) { throw 'Could not determine the EX core compiler version.' }
    $exCoreBaseFlags = @('-std=c++20', '-O3', '-march=x86-64', '-shared', '-static', '-Wl,--no-insert-timestamp')
    $exCoreSources = [ordered]@{}
    foreach ($source in Get-ChildItem -LiteralPath (Join-Path $app $exCorePath) -File -Recurse | Sort-Object FullName) {
        if ($source.Extension -in @('.cpp', '.cc', '.cxx', '.h', '.hpp', '.inl')) {
            $relative = [IO.Path]::GetRelativePath($app, $source.FullName).Replace('\', '/')
            $exCoreSources[$relative] = Get-Sha256 $source.FullName
        }
    }
    $exCoreVariants = [ordered]@{}
    $exCoreTargets = @('generic')
    # Older snapshots support the exact Generic ABI and may still be packaged.
    if ($IncludeAvx2 -and (Test-Path -LiteralPath (Join-Path $app "$exCorePath/midgame.inl"))) {
        $exCoreTargets += 'avx2'
    }
    Push-Location -LiteralPath (Join-Path $app $exCorePath)
    try {
        foreach ($targetName in $exCoreTargets) {
            $exCoreFlags = $exCoreBaseFlags
            $exCoreName = 'reversi_ex_core.dll'
            if ($targetName -eq 'avx2') {
                $exCoreFlags += '-mavx2'
                $exCoreName = 'reversi_ex_core_avx2.dll'
            }
            & g++ @exCoreFlags 'ex_core.cpp' '-o' $exCoreName
            if ($LASTEXITCODE -ne 0) { throw "EX core $targetName build failed." }
            $relative = "$exCorePath/$exCoreName"
            $exCoreBinary = Join-Path $app $relative
            $exCoreVariants[$targetName] = [ordered]@{
                flags = $exCoreFlags
                binary = $relative
                binary_sha256 = Get-Sha256 $exCoreBinary
            }
            # Load the static-linked DLL via ctypes without PyInstaller rewriting its bytes.
            $buildArgs += @('--add-data', "${exCoreBinary}:$exCorePath")
        }
    } finally {
        Pop-Location
    }
    $exCoreBuild = [ordered]@{
        compiler = $exCoreCompiler
        compiler_target = $exCoreTarget
        flags = $exCoreVariants.generic.flags
        source = $exCoreSource
        source_sha256 = $exCoreSources[$exCoreSource]
        binary = $exCoreVariants.generic.binary
        binary_sha256 = $exCoreVariants.generic.binary_sha256
        sources = $exCoreSources
        variants = $exCoreVariants
    }
}
$nativeBinaries = [ordered]@{}
foreach ($variant in $variants) {
    $name = "egaroucid-bridge-$variant.exe"
    $hash = $nativeManifest.binaries[$name]
    if ($variant -eq 'avx2' -and -not ($nativeManifest.variants.avx2.flags -contains '-mavx2')) {
        throw 'The native build manifest does not describe an AVX2 bridge.'
    }
    $staged = Join-Path $nativeStage $name
    Copy-File (Join-Path $NativeBuildDirectory $name) $staged
    Assert-Sha256 $staged $hash
    $nativeBinaries[$name] = $hash
    # The static bridge is a separate program. Do not let dependency collection
    # rewrite it or inherit DLLs found on the build machine's PATH.
    $buildArgs += @('--add-data', "${staged}:$target")
}

$assetNames = @('resources/eval.egev2', 'resources/eval_move_ordering_end.egev',
    'resources/book.egbk3', 'resources/hash/hash25.eghs')
if ($nativeLock.assets.Count -ne $assetNames.Count -or $nativeManifest.assets.Count -ne $assetNames.Count) {
    throw 'Unexpected Egaroucid asset set. Confirm redistribution terms before changing the package.'
}
foreach ($relative in $assetNames) {
    $hash = $nativeLock.assets[$relative]
    if ($nativeManifest.assets[$relative] -ne $hash) { throw "Native manifest disagrees for $relative." }
    $staged = Join-Path $nativeStage $relative
    Copy-File (Join-Path $NativeBuildDirectory $relative) $staged
    Assert-Sha256 $staged $hash
    $upstreamBlob = & git --no-replace-objects -C $UpstreamRoot rev-parse "${nativeCommit}:bin/$relative"
    if ($LASTEXITCODE -ne 0) { throw "Could not resolve upstream asset: $relative" }
    $stagedBlob = & git -C $UpstreamRoot hash-object --no-filters -- $staged
    if ($LASTEXITCODE -ne 0 -or $stagedBlob -ne $upstreamBlob) {
        throw "Staged asset differs from the fixed upstream asset: $relative"
    }
    $destination = "$target/$($relative.Substring(0, $relative.LastIndexOf('/')))"
    $buildArgs += @('--add-data', "${staged}:$destination")
}

$fontDir = Join-Path $app 'assets/fonts'
$fontLock = Read-Json (Join-Path $fontDir 'asset-lock.json')
foreach ($name in @('BIZUDPGothic-Regular.ttf', 'OFL.txt')) {
    $file = Join-Path $fontDir $name
    Assert-Sha256 $file $fontLock.files[$name].sha256
    $buildArgs += @('--add-data', "${file}:assets/fonts")
}
$buildArgs += @('--add-data', "${fontDir}/asset-lock.json:assets/fonts")

$previousCache = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $work 'cache'
    & $python -I -m PyInstaller @buildArgs (Join-Path $app 'src/reversi_ex/__main__.py')
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller exited with code $LASTEXITCODE." }
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
}

$executable = Join-Path $runtime 'ReversiEX.exe'
$readCertificate = @'
import pefile
import sys

with pefile.PE(sys.argv[1], fast_load=True) as image:
    security = pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]
    certificate = image.OPTIONAL_HEADER.DATA_DIRECTORY[security]
    print(certificate.VirtualAddress, certificate.Size)
'@
$certificate = & $python -I -c $readCertificate $executable
if ($LASTEXITCODE -ne 0 -or $certificate -ne '0 0') {
    throw 'The Windows README documents unsigned executables. Could not verify that the build is unsigned.'
}

function Invoke-ExVerification([string] $variant) {
    $sourceReport = Join-Path $work "source-ex-$variant.json"
    $frozenReport = Join-Path $work "frozen-ex-$variant.json"
    & $python -I -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from reversi_ex.ai.verification import write_ex_verification; write_ex_verification(Path(sys.argv[2]))' (Join-Path $app 'src') $sourceReport
    if ($LASTEXITCODE -ne 0) { throw "EX $variant verification failed against the source snapshot." }
    $probe = Start-Process -FilePath (Join-Path $runtime 'ReversiEX.exe') -PassThru `
        -ArgumentList ('--verify-ex "' + $frozenReport + '"')
    if (-not $probe.WaitForExit(30000)) {
        $probe.Kill($true)
        throw "Frozen EX $variant verification timed out."
    }
    if ($probe.ExitCode -ne 0) { throw "Frozen EX $variant verification failed." }
    Assert-Sha256 $frozenReport (Get-Sha256 $sourceReport)
    $report = Read-Json $frozenReport
    if ($null -ne $exCoreBuild -and $report.native_core.backend -notlike "ex-native-$variant-*") {
        throw "The installed EX $variant core was not exercised during verification."
    }
    $report
}

$exVerification = $null
$exAvx2Verification = $null
if (Test-Path -LiteralPath (Join-Path $app 'src/reversi_ex/ai/verification.py')) {
    $previousExCore = $env:REVERSI_EX_NATIVE_CORE
    $previousForceGeneric = $env:REVERSI_EX_FORCE_GENERIC
    try {
        $env:REVERSI_EX_NATIVE_CORE = $null
        $env:REVERSI_EX_FORCE_GENERIC = '1'
        $exVerification = Invoke-ExVerification 'generic'
        if ($null -ne $exCoreBuild -and $exCoreBuild.variants.Contains('avx2')) {
            $avx2 = & $python -I -c 'from ctypes import windll; print(int(bool(windll.kernel32.IsProcessorFeaturePresent(40))))'
            if ($LASTEXITCODE -ne 0 -or $avx2 -notmatch '^[01]$') { throw 'EX AVX2 capability check failed.' }
            if ($avx2 -eq '1') {
                $env:REVERSI_EX_FORCE_GENERIC = $null
                $optimized = Invoke-ExVerification 'avx2'
                $genericResult = ConvertTo-Json -InputObject $exVerification -Compress -Depth 24
                $avx2Result = ConvertTo-Json -InputObject $optimized -Compress -Depth 24
                if ($genericResult -cne ($avx2Result -creplace 'ex-native-avx2-', 'ex-native-generic-')) {
                    throw 'EX AVX2 verification disagrees with Generic.'
                }
                $exAvx2Verification = [ordered]@{ status = 'verified'; report = $optimized }
            } else {
                $exAvx2Verification = [ordered]@{ status = 'host_unsupported' }
            }
        }
    } finally {
        $env:REVERSI_EX_NATIVE_CORE = $previousExCore
        $env:REVERSI_EX_FORCE_GENERIC = $previousForceGeneric
    }
}

& (Join-Path $app 'tools/package-windows.ps1') -Runtime $runtime -SourceBundle $sourceBundle `
    -SourceCommit $commit -AppVersion $appVersion -App $app -Upstream $upstream -NativeCommit $nativeCommit `
    -GenerationCommit $generationCommit -Environment $environment -Dependencies $dependencies `
    -NativeBinaries $nativeBinaries -NativeAssets $nativeLock.assets -FontAssets $fontLock.files `
    -ExVerification $exVerification -ExCoreBuild $exCoreBuild -ExAvx2Verification $exAvx2Verification

[IO.Directory]::CreateDirectory((Split-Path -Parent $output)) | Out-Null
# Directory.Move fails if a parallel invocation already published this target.
[IO.Directory]::Move($publish, $output)
Get-Item -LiteralPath (Join-Path $output 'ReversiEX')
Get-Content -LiteralPath (Join-Path $output 'SHA256SUMS.txt')
