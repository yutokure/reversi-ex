param(
    [Parameter(Mandatory)]
    [string] $UpstreamRoot
)

$ErrorActionPreference = 'Stop'
$upstream = (Resolve-Path -LiteralPath $UpstreamRoot).Path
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
foreach ($asset in $lock.assets.PSObject.Properties) {
    $source = Join-Path $upstream ('bin/' + $asset.Name)
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $source).Hash -ne $asset.Value) {
        throw "SHA-256 mismatch for $($asset.Name)"
    }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    $flags = @('-std=c++20', '-O2', '-march=x86-64', '-DHAS_NO_AVX2', '-pthread', '-static')
    $compiler = (& g++ --version | Select-Object -First 1)
    if ($LASTEXITCODE -ne 0) { throw 'g++ is required' }
    $buildId = @{
        cpu_target = 'Windows x86-64 Generic'
        compiler = $compiler
        flags = $flags
        upstream_commit = $commit
        bridge_source_sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath 'bridge.cpp').Hash.ToLowerInvariant()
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
    & g++ @flags '-I' "$upstream/src" 'bridge.cpp' '-o' 'build/egaroucid-bridge-generic.exe'
    if ($LASTEXITCODE -ne 0) { throw 'Generic bridge build failed' }
    & g++ @flags '-I' "$upstream/src" 'console_reference.cpp' '-o' 'build/egaroucid-console-generic.exe'
    if ($LASTEXITCODE -ne 0) { throw 'Generic Console build failed' }
    foreach ($name in @('egaroucid-bridge-generic.exe', 'egaroucid-console-generic.exe')) {
        $buildId.binaries[$name] = (Get-FileHash -Algorithm SHA256 -LiteralPath "build/$name").Hash.ToLowerInvariant()
    }
    $buildId | ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 -LiteralPath 'build/build-manifest.json'
    $buildId | ConvertTo-Json -Depth 5
} finally {
    Pop-Location
}
