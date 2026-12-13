$ErrorActionPreference = 'Stop'
$previous = $env:PYO3_PYTHON
Push-Location $PSScriptRoot
try {
    $env:PYO3_PYTHON = (Resolve-Path '../../.venv/Scripts/python.exe').Path
    cargo build --release --offline --locked --manifest-path guard/Cargo.toml --target-dir guard/target --features extension-module
    if ($LASTEXITCODE) { throw 'Guard build failed.' }
    Copy-Item -LiteralPath 'guard/target/release/agx_guard.dll' -Destination 'agx_guard.pyd' -Force
    & $env:PYO3_PYTHON -I -B -c "import sys; sys.path.insert(0, '.'); import agx_guard; assert agx_guard.email_id('river@example.invalid')"
    if ($LASTEXITCODE) { throw 'Guard import failed.' }
} finally {
    $env:PYO3_PYTHON = $previous
    Pop-Location
}
