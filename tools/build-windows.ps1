$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv/Scripts/python.exe'
$source = Join-Path $repo 'src'
$work = Join-Path $repo 'build/reversi-ex-win'
$dist = Join-Path $repo 'dist'
$generationPack = Join-Path $repo 'vendor/yu_roguelike_generation'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Missing $python. Install requirements-windows.lock in the Windows .venv."
}

$buildArgs = @(
    '--name', 'ReversiEX'
    '--onedir', '--windowed', '--noconfirm'
    '--paths', $source
    '--specpath', $work
    '--workpath', $work
    '--distpath', $dist
    '--collect-binaries', 'py_mini_racer'
    '--collect-data', 'py_mini_racer'
)

$previousCache = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $work 'cache'
    if (Test-Path -LiteralPath (Join-Path $source 'reversi_ex/generation/probe.py') -PathType Leaf) {
        $buildArgs += @('--add-data', "$generationPack;vendor/yu_roguelike_generation")
    }
    & $python -m PyInstaller @buildArgs (Join-Path $source 'reversi_ex/__main__.py')
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller exited with code $LASTEXITCODE."
    }
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
}
