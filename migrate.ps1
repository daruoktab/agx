[CmdletBinding(DefaultParameterSetName='Plan')]
param(
    [Parameter(Mandatory,ParameterSetName='Apply')][switch]$Apply,
    [Parameter(Mandatory,ParameterSetName='Restore')][string]$RestoreFrom
)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'scripts\ReleaseTools.ps1')
$homeDir=(Resolve-Path -LiteralPath $env:USERPROFILE).Path
$base=Join-Path $homeDir '.gemini'
$cfg=Join-Path $base 'config'
$rules=Join-Path $cfg 'rules'
$rule=Join-Path $rules 'model-routing.md'
$plugins=Join-Path $cfg 'plugins'
$active=Join-Path $plugins 'agx-relay'
$backups=Join-Path $base 'backups'
$package=Join-Path $PSScriptRoot 'dist\antigravity'
$policy=Join-Path $PSScriptRoot 'plugin\model-routing.md'
$legacyRuleHash='BD7491D09CE80EF38E3F560A1A92B228646AEDF39A06F08A9389F778A24336E4'
$previousRuleHash='8AFDE59DCE9E4E9B8228343F03B59F8CE987C0460E0D49E70B03CBBA33268EA0'
foreach ($dir in @($base,$cfg,$plugins,$active,$rules,$rule,$policy)) {Assert-AgxOrdinaryPath $dir}
if (@(Get-ChildItem -Force -LiteralPath $rules -Filter '*.md' -File).Count -ne 1) {
    throw 'Additional global rules detected. Review them before migrating.'
}
$installed=Get-AgxInstalled
if (!$installed -or $installed.path -ne $active -or !$installed.enabled) {throw 'Expected one enabled local AGX installation.'}
$newHash=(Get-FileHash -LiteralPath $policy).Hash
$activeHash=(Get-FileHash -LiteralPath $rule).Hash
Assert-AgxPackage $package 'antigravity' $PSScriptRoot
$null=Get-AgxInventory $active
function Set-AgxPolicy([string]$Source) {
    $tmp=Join-Path $rules ('.agx-'+[guid]::NewGuid().ToString('N')+'.tmp')
    [IO.File]::Copy($Source,$tmp,$false)
    [IO.File]::Replace($tmp,$rule,[System.Management.Automation.Language.NullString]::Value)
    if ((Get-FileHash -LiteralPath $rule).Hash -ne (Get-FileHash -LiteralPath $Source).Hash) {
        throw 'Global rule integrity check failed'
    }
}
function Install-AgxChecked([string]$Source) {
    # agy install over an existing ID retains the previous import component list.
    # Reset only this plugin's registration, after the snapshot has been verified.
    $existing=Get-AgxInstalled
    if ($existing) {
        if ($existing.path -ne $active -or $existing.name -ne 'agx-relay') {throw 'Unexpected plugin path'}
        & agy.exe plugin uninstall agx-relay | Out-Host
        if ($LASTEXITCODE) {throw 'Could not refresh AGX registration'}
    }
    & agy.exe plugin install $Source | Out-Host
    if ($LASTEXITCODE) {throw 'Plugin installation failed'}
    if (!(Test-AgxSameTree $Source $active)) {throw 'Installed files differ from the selected package'}
    $expected=(Get-Content -LiteralPath (Join-Path $Source 'plugin.json') -Raw | ConvertFrom-Json).version
    $entry=Get-AgxInstalled
    if ($entry.version -ne $expected -or !$entry.enabled -or $entry.path -ne $active) {throw 'Registry verification failed'}
    if ($expected -eq '2.0.1' -and ($entry.agents -or $entry.hooks -or $entry.mcpServers -or
        ($entry.skills | Sort-Object) -join ',' -ne 'agx-gemini,agx-research' -or
        ($entry.rules -join ',') -ne 'agx-research.md')) {throw 'Unexpected active capabilities'}
    if ($expected -eq '2.0.1') {
        $record=(Get-Content -LiteralPath (Join-Path $cfg 'import_manifest.json') -Raw | ConvertFrom-Json).imports | Where-Object name -eq 'agx-relay'
        if (($record.components | Sort-Object) -join ',' -ne 'rules,skills') { throw 'Registration contains obsolete components' }
    }
}
function Get-AgxSnapshot([string]$Folder) {
    $entries=@(Get-AgxInventory (Join-Path $Folder 'agx-relay') | Sort-Object)
    $hash=(Get-FileHash -LiteralPath (Join-Path $Folder 'model-routing.md')).Hash
    return ($entries + $hash) -join '|'
}
if ($RestoreFrom) {
    $snapshot=(Resolve-Path -LiteralPath $RestoreFrom).Path
    if ((Split-Path $snapshot -Parent) -ne $backups -or (Split-Path $snapshot -Leaf) -notmatch '^agx-research-v2-[0-9-]+$') {
        throw 'Expected a migration snapshot in the current Antigravity backup directory.'
    }
    foreach ($dir in @($backups,$snapshot,(Join-Path $snapshot 'model-routing.md'))) {Assert-AgxOrdinaryPath $dir}
    $saved=Join-Path $snapshot 'agx-relay'
    $savedRule=Join-Path $snapshot 'model-routing.md'
    if ((Get-AgxSnapshot $snapshot) -cne (Get-Content -LiteralPath (Join-Path $snapshot 'inventory.txt') -Raw).Trim()) {
        throw 'Snapshot integrity check failed.'
    }
    if ($activeHash -ne $newHash -or !(Test-AgxSameTree $active $package)) {throw 'Active installation has changed. Refusing to overwrite it.'}
    try {
        Install-AgxChecked $saved
        Set-AgxPolicy $savedRule
    } catch {
        Install-AgxChecked $package
        Set-AgxPolicy $policy
        throw
    }
    Write-Output 'Previous AGX installation and rule restored.'
    return
}
if ($installed.version -eq '2.0.1' -and $activeHash -eq $newHash -and (Test-AgxSameTree $active $package)) {
    Write-Output 'AGX Research is already current.'
    return
}
if (!(($installed.version -eq '1.2.0' -and $activeHash -eq $legacyRuleHash) -or
      ($installed.version -eq '2.0.0' -and $activeHash -eq $previousRuleHash))) {
    throw 'Unexpected version or customized global rule. Nothing changed.'
}
& agy.exe plugin validate $package --strict | Out-Host
if ($LASTEXITCODE) {throw 'Package validation failed'}
if (!$Apply) { Write-Output "Ready to back up AGX $($installed.version) and model-routing.md and install AGX Research 2.0.1."; return }
if (!(Test-Path -LiteralPath $backups)) {New-Item -ItemType Directory -Path $backups | Out-Null}
Assert-AgxOrdinaryPath $backups
$snapshot=Join-Path $backups ('agx-research-v2-'+(Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $snapshot | Out-Null
$saved=Join-Path $snapshot 'agx-relay'
$savedRule=Join-Path $snapshot 'model-routing.md'
Copy-Item -LiteralPath $active -Destination $saved -Recurse -Force
Copy-Item -LiteralPath $rule -Destination $savedRule
if (!(Test-AgxSameTree $active $saved) -or (Get-FileHash -LiteralPath $savedRule).Hash -ne $activeHash) {throw 'Backup verification failed'}
Get-AgxSnapshot $snapshot | Set-Content -LiteralPath (Join-Path $snapshot 'inventory.txt') -Encoding ascii
Write-Output "Backup $snapshot"
if ((Get-FileHash -LiteralPath $rule).Hash -ne $activeHash -or !(Test-AgxSameTree $saved $active)) {throw 'Installation changed during backup.'}
try {
    Set-AgxPolicy $policy
    Install-AgxChecked $package
} catch {
    if (!(Test-Path -LiteralPath $active) -or !(Test-AgxSameTree $saved $active)) {Install-AgxChecked $saved}
    if ((Get-FileHash -LiteralPath $rule).Hash -ne $activeHash) {Set-AgxPolicy $savedRule}
    throw
}
Write-Output 'AGX Research installed and verified.'
