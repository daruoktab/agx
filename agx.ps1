# AGX Research has no login or session store. Do not pass arbitrary arguments through.
param([string]$Command='status')
$ErrorActionPreference='Stop'
if ($args.Count -or $Command -ne 'status') {
    Write-Output 'Use .\agx.ps1 status and manage sign-in in Antigravity. Research commands are /agx-research and /agx-gemini.'
    exit 2
}
$exe=Join-Path $env:USERPROFILE 'AppData\Local\agy\bin\agy.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Antigravity CLI not found at its Windows installation path.' }
$null = & $exe login --status 2>$null
$code=$LASTEXITCODE
if ($code -eq 0) {
    Write-Output 'Antigravity is signed in. AGX uses the host session. Gemini Apps is manual.'
} else {
    Write-Output 'Antigravity is signed out or unavailable. Sign in through Antigravity.'
}
exit $code
