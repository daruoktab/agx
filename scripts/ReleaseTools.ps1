# Shared Windows release checks. Restrict distribution to the small declarative surface.
$AgxPackageFiles = @{
    antigravity = @('plugin.json','assets/logo.svg','rules/agx-research.md','skills/agx-research/SKILL.md','skills/agx-gemini/SKILL.md')
    gemini = @('gemini-extension.json','GEMINI.md','commands/agx-research.toml','commands/agx-gemini.toml')
}

function Assert-AgxOrdinaryPath([string]$Path) {
    $item = Get-Item -Force -LiteralPath $Path -ErrorAction Stop
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing a linked path: $Path" }
}

function Get-AgxInventory([string]$Path) {
    Assert-AgxOrdinaryPath $Path
    $base = (Resolve-Path -LiteralPath $Path).Path
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($base)
    while ($pending.Count) {
        foreach ($f in Get-ChildItem -LiteralPath $pending.Pop() -Force) {
            if ($f.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected link in $base" }
            if ($f.PSIsContainer) { $pending.Push($f.FullName); continue }
            $relative = $f.FullName.Substring($base.Length + 1).Replace('\','/')
            if ($relative -match '(?i)(^|/)(cookie\.txt|session_state\.json|.*\.env|mcp_tasks/|mcp_relays/|.*\.dpapi|.*\.log)') {
                throw 'Unexpected session data in the package. Stopped before copying it.'
            }
            $relative + ' ' + (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash
        }
    }
}

function Test-AgxSameTree([string]$First,[string]$Second) {
    $a = @(Get-AgxInventory $First | Sort-Object)
    $b = @(Get-AgxInventory $Second | Sort-Object)
    return $a.Count -gt 0 -and ($a -join '|') -ceq ($b -join '|')
}

function Assert-AgxPackage([string]$Root,[string]$Kind,[string]$Repo) {
    $files = $AgxPackageFiles[$Kind]
    $inventory = @(Get-AgxInventory $Root)
    if (!$files -or $inventory.Count -ne ($files.Count+1)) { throw "Unexpected file count in $Kind" }
    $manifest = Get-Content -LiteralPath (Join-Path $Root $files[0]) -Raw | ConvertFrom-Json
    if ($manifest.name -ne 'agx-relay' -or $manifest.version -ne '2.0.1') { throw "Incorrect $Kind manifest" }
    foreach ($file in ($files + 'LICENSE')) {
        $source = if ($file -eq 'LICENSE') {Join-Path $Repo 'LICENSE'} else {Join-Path $Repo "plugin/$Kind/$file"}
        $expected = (Get-FileHash -LiteralPath $source).Hash
        if ($inventory -cnotcontains "$file $expected") {throw "Missing or changed release file: $file"}
        $text = Get-Content -LiteralPath (Join-Path $Root $file) -Raw
        if ($text -match '(?i)mcpServers|__Secure-|GEMINI_COOKIE|agx_(relay|task|cli)|batchexecute|<script|!{|\b(webchannel|graphql|hooks|sidecars|run_shell_command)\b') {
            throw "Unexpected integration in $file"
        }
    }
}

function Get-AgxInstalled {
    $json = & agy.exe plugin list --json
    if ($LASTEXITCODE) { throw 'Unable to read the installed plugin list.' }
    return (($json -join [Environment]::NewLine) | ConvertFrom-Json) | Where-Object name -eq 'agx-relay'
}
