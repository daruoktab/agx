[CmdletBinding()]
param(
    [ValidateSet('None','Antigravity','Gemini','Both')]
    [string]$Install='None',
    [switch]$Test
)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'scripts\ReleaseTools.ps1')
$dist=Join-Path $PSScriptRoot 'dist'
$target=Join-Path $PSScriptRoot 'target'
foreach ($dir in @($dist,$target)) {
    if (!(Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
    Assert-AgxOrdinaryPath $dir
}
$stage=Join-Path $target ('release-'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
$kinds=@('antigravity','gemini')
foreach ($kind in $kinds) {
    $root=Join-Path $stage $kind
    $source=Join-Path $PSScriptRoot "plugin/$kind"
    $sources=@(Get-AgxInventory $source)
    if ($sources.Count -ne $AgxPackageFiles[$kind].Count) {throw "Unexpected $kind source files"}
    foreach ($file in $AgxPackageFiles[$kind]) {
        $out=Join-Path $root $file
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $out) | Out-Null
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination $out
    }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'LICENSE') -Destination $root
    Assert-AgxPackage $root $kind $PSScriptRoot
    $old=Join-Path $dist $kind
    if (Test-Path -LiteralPath $old) {
        $null = Get-AgxInventory $old
        $manifest=Join-Path $old $AgxPackageFiles[$kind][0]
        if ((Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).name -ne 'agx-relay') {throw "Unknown package in $old"}
    }
}
if (Get-Command agy.exe -ErrorAction SilentlyContinue) {
    & agy.exe plugin validate (Join-Path $stage 'antigravity') --strict
    if ($LASTEXITCODE) {throw 'Antigravity validation failed'}
} elseif ($Test -or $Install -in 'Antigravity','Both') {throw 'Install Antigravity CLI to validate the plugin.'}

# Publish only validated directories. Preserve the previous build outside dist.
try {
    foreach ($kind in $kinds) {
        $out=Join-Path $dist $kind
        $next=Join-Path $stage $kind
        if (Test-Path -LiteralPath $out) {
            if (Test-AgxSameTree $next $out) {continue}
            Move-Item -LiteralPath $out -Destination (Join-Path $stage "previous-$kind")
        }
        Move-Item -LiteralPath $next -Destination $out
        Assert-AgxPackage $out $kind $PSScriptRoot
    }
} catch {
    foreach ($kind in $kinds) {
        $old=Join-Path $stage "previous-$kind"
        $out=Join-Path $dist $kind
        if (Test-Path -LiteralPath $old) {
            if (Test-Path -LiteralPath $out) { Move-Item -LiteralPath $out -Destination (Join-Path $stage "failed-$kind") }
            Move-Item -LiteralPath $old -Destination $out
        }
    }
    throw
}
Write-Output "AGX Research 2.0.1 ready in $dist"
if ($Install -in 'Antigravity','Both') {
    if (Get-AgxInstalled) {throw 'Already installed. Use .\migrate.ps1 -Apply for version 1.x.'}
    & agy.exe plugin install (Join-Path $dist 'antigravity')
    if ($LASTEXITCODE) {throw 'Antigravity installation failed'}
}
if ($Install -in 'Gemini','Both') {
    & gemini extensions install (Join-Path $dist 'gemini')
    if ($LASTEXITCODE) {throw 'Gemini CLI installation failed'}
}
