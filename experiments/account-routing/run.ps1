[CmdletBinding(DefaultParameterSetName='Demo')]
param(
    [Parameter(ParameterSetName='Test')][switch]$Test,
    [Parameter(ParameterSetName='Check')][switch]$Check,
    [Parameter(ParameterSetName='Enroll')][switch]$Enroll,
    [Parameter(ParameterSetName='Serve')][switch]$Serve
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '..\..\.venv\Scripts\python.exe'
$scriptName = if ($Check -or $Serve -or $Enroll) { 'follow_host.py' } else { 'lab.py' }
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The project .venv with Python 3.12 is required.'
}
if (($Test -or $Check -or $Serve -or $Enroll) -and -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'agx_guard.pyd'))) {
    throw 'Build the guard first with .\experiments\account-routing\build-guard.ps1.'
}
if ($Test) {
    & $python -I -B -X utf8 -m unittest discover -v -s $PSScriptRoot
    exit $LASTEXITCODE
}
$options = @()
if ($Serve) { $options += '--serve' }
if ($Enroll) { $options += '--enroll' }
& $python -E -s -B -X utf8 (Join-Path $PSScriptRoot $scriptName) @options
exit $LASTEXITCODE
