param(
    [Parameter(Mandatory)]
    [string] $UpstreamRoot
)

$ErrorActionPreference = 'Stop'
$upstream = (Resolve-Path -LiteralPath $UpstreamRoot).Path
$upstreamSource = $upstream.Replace('\', '/') + '/src'
$upstreamSourcePrefix = 'egaroucid-upstream/src'
$sourcePathFlag = "-ffile-prefix-map=$upstreamSource=$upstreamSourcePrefix"
$lock = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'asset-lock.json') |
    ConvertFrom-Json
$commit = & git --no-optional-locks -C $upstream rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $commit -ne $lock.upstream.commit) {
    throw "Expected Egaroucid commit $($lock.upstream.commit), found $commit"
}
$upstreamChanges = & git --no-optional-locks -C $upstream status --porcelain --untracked-files=all -- src
if ($LASTEXITCODE -ne 0 -or $upstreamChanges) {
    throw 'Egaroucid src/ must match the pinned checkout'
}
$sourceDateEpoch = & git --no-optional-locks -C $upstream show -s --format=%ct $commit
if ($LASTEXITCODE -ne 0 -or $sourceDateEpoch -notmatch '^\d+$') {
    throw 'Could not determine the pinned source timestamp'
}
foreach ($asset in $lock.assets.PSObject.Properties) {
    $source = Join-Path $upstream ('bin/' + $asset.Name)
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $source).Hash -ne $asset.Value) {
        throw "SHA-256 mismatch for $($asset.Name)"
    }
}

$previousSourceDateEpoch = $env:SOURCE_DATE_EPOCH
Push-Location -LiteralPath $PSScriptRoot
try {
    $env:SOURCE_DATE_EPOCH = $sourceDateEpoch
    $commonFlags = @('-std=c++20', '-O2', '-march=x86-64', '-pthread', '-static', '-Wl,--no-insert-timestamp')
    $target = & g++ -dumpmachine
    if ($LASTEXITCODE -ne 0 -or $target -ne 'x86_64-w64-mingw32') {
        throw 'The x86-64 MinGW-w64 g++ compiler is required'
    }
    $compiler = (& g++ --version | Select-Object -First 1)
    if ($LASTEXITCODE -ne 0) { throw 'g++ is required' }
    $variants = [ordered]@{
        generic = @{
            cpu_target = 'Windows x86-64 Generic'
            flags = $commonFlags + @('-DHAS_NO_AVX2')
        }
        avx2 = @{
            cpu_target = 'Windows x86-64 AVX2'
            flags = $commonFlags + @('-mavx2', '-mbmi', '-mbmi2', '-mpopcnt')
        }
    }
    $buildId = [ordered]@{
        compiler = $compiler
        compiler_target = $target
        source_date_epoch = $sourceDateEpoch
        upstream_source_prefix = $upstreamSourcePrefix
        variants = $variants
        upstream_commit = $commit
        bridge_source_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath 'bridge.cpp').Hash.ToLowerInvariant()
        bridge_recipe_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath 'build.ps1').Hash.ToLowerInvariant()
        console_adapter_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath 'console_reference.cpp').Hash.ToLowerInvariant()
        assets = $lock.assets
        binaries = [ordered]@{}
    }
    New-Item -ItemType Directory -Force 'build' | Out-Null
    foreach ($asset in $lock.assets.PSObject.Properties) {
        $source = Join-Path $upstream ('bin/' + $asset.Name)
        $destination = Join-Path 'build' $asset.Name
        New-Item -ItemType Directory -Force (Split-Path -Parent $destination) | Out-Null
        Copy-Item -LiteralPath $source -Destination $destination
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $destination).Hash -ne $asset.Value) {
            throw "Staged asset failed SHA-256 verification: $($asset.Name)"
        }
    }

    # Relative arguments to the linker work when the project path contains Japanese characters.
    # Compile against a private copy. Only the bridge accesses this flag from
    # a control thread. The reference Console still uses the pinned headers.
    New-Item -ItemType Directory -Force 'build/upstream-src' | Out-Null
    Copy-Item -LiteralPath (Join-Path $upstream 'src/engine') -Destination 'build/upstream-src' -Recurse -Force
    $commonPath = Join-Path (Get-Location).Path 'build/upstream-src/engine/common.hpp'
    $common = [System.IO.File]::ReadAllText($commonPath)
    $declaration = 'bool global_searching = true;'
    if ([regex]::Matches($common, [regex]::Escape($declaration)).Count -ne 1) {
        throw 'Pinned search flag declaration changed'
    }
    [System.IO.File]::WriteAllText($commonPath, $common.Replace($declaration, 'std::atomic_bool global_searching{true};'))
    $buildId.bridge_engine_common_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $commonPath).Hash.ToLowerInvariant()
    foreach ($variant in $variants.Keys) {
        $flags = $variants[$variant].flags
        & g++ @flags $sourcePathFlag '-I' 'build/upstream-src' '-I' $upstreamSource 'bridge.cpp' '-o' "build/egaroucid-bridge-$variant.exe"
        if ($LASTEXITCODE -ne 0) { throw "$variant bridge build failed" }
        & g++ @flags $sourcePathFlag '-I' $upstreamSource 'console_reference.cpp' '-o' "build/egaroucid-console-$variant.exe"
        if ($LASTEXITCODE -ne 0) { throw "$variant Console build failed" }
        foreach ($name in @("egaroucid-bridge-$variant.exe", "egaroucid-console-$variant.exe")) {
            $buildId.binaries[$name] = (Get-FileHash -Algorithm SHA256 -LiteralPath "build/$name").Hash.ToLowerInvariant()
        }
    }
    $buildId | ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 -LiteralPath 'build/build-manifest.json'
    $buildId | ConvertTo-Json -Depth 5
} finally {
    $env:SOURCE_DATE_EPOCH = $previousSourceDateEpoch
    Pop-Location
}
