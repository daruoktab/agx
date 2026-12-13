#Requires -Version 7.2
[CmdletBinding(DefaultParameterSetName='Online')]
param(
    [Parameter(ParameterSetName='Offline')][switch]$Offline,
    [Parameter(ParameterSetName='Record')][ValidatePattern('^[a-f0-9]{40}$')][string]$MarkReviewed
)
$ErrorActionPreference='Stop'
$repo='xsser/agx'
$root=Split-Path -Parent $PSScriptRoot
$ref='refs/remotes/upstream/main'
$checkpoint=Join-Path $root 'upstream.json'
$target=Join-Path $root 'target'
$report=Join-Path $target 'upstream-review.md'
$snapshot=Join-Path $target 'upstream-seen.json'

function Invoke-AgxGit {
    $result=& git --no-pager @args
    if ($LASTEXITCODE) {throw "Git failed ($($args[0])). No changes were integrated."}
    $result
}

function Get-AgxReleaseMetadata {
    $rows=& gh api --hostname github.com --paginate "repos/$repo/releases?per_page=100" --jq '.[] | select(.draft == false) | [.id, (.tag_name|@uri), .published_at, .updated_at, .prerelease] | @tsv'
    if ($LASTEXITCODE) {throw 'Cannot check GitHub releases. Check gh auth status or use -Offline for commits only.'}
    $rows | ForEach-Object { $_ -replace '\t',' ' } | Sort-Object
}

function Get-AgxAdvice([string]$path) {
    switch -Regex ($path) {
        '^(plugin/|gemini/commands/|native/|tests/|.*\.ps1$|Cargo\.)' {return 'Compare with the Windows skills, build and tests'}
        '(^|/)(chrome_cookie|mcp_http|vertex_gateway|mcp_server|agx_cli|mcp_relay_agent)\.py$|^(bin/|install\.sh|build\.sh|\.github/workflows/)' {return 'Review manually for security fixes. Keep relay, credentials and executables out of v2'}
        '^(src/|scripts/)' {return 'Check reusable fixes and regression tests. Keep legacy code isolated'}
        '(^README|^docs/|^assets/|^LICENSE)' {return 'Review attribution or documentation. Keep one README'}
        default {return 'Inspect purpose and dependencies before porting'}
    }
}

function ConvertTo-AgxLiteral([string]$text) {
    # Render upstream strings as inert code spans. No remote command is evaluated.
    return ($text -replace '[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\x60|<>]','?')
}

Push-Location -LiteralPath $root
try {
    $before=Get-Content -Raw -LiteralPath $checkpoint | ConvertFrom-Json
    $base=$before.commit
    if ($base -cnotmatch '^[0-9a-f]{40}$') {throw 'Invalid upstream.json commit.'}
    if (!(Test-Path -LiteralPath $target)) {New-Item -ItemType Directory -Path $target | Out-Null}
    foreach ($file in @($checkpoint,$target,$report,$snapshot)) {
        if ((Test-Path -LiteralPath $file) -and ((Get-Item -LiteralPath $file -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Refusing a linked checkpoint or report path.'
        }
    }
    if (!$Offline) {
        if (@(Invoke-AgxGit remote) -notcontains 'upstream') {
            Invoke-AgxGit remote add --no-tags upstream "https://github.com/$repo.git"
        }
        $url=Invoke-AgxGit remote get-url upstream
        if ($url -notmatch '^(https://github\.com/|git@github\.com:)xsser/agx(\.git)?$') {
            throw 'The upstream remote must point to github.com/xsser/agx.'
        }
        Invoke-AgxGit fetch --no-tags --no-recurse-submodules --no-write-fetch-head upstream "refs/heads/main:$ref"
        $tags=@(Invoke-AgxGit ls-remote --refs --tags upstream | ForEach-Object {$_ -replace '\trefs/tags/',' '} | Sort-Object)
        $releases=@(Get-AgxReleaseMetadata)
    }
    $tip=Invoke-AgxGit rev-parse --verify "$ref^{commit}"
    & git merge-base --is-ancestor $base $tip
    if ($LASTEXITCODE) {throw 'Upstream history diverged from the checkpoint. Inspect it manually.'}
    $count=Invoke-AgxGit rev-list --count "$base..$tip"
    $paths=@(Invoke-AgxGit diff --no-ext-diff --no-textconv --name-only --no-renames $base $tip --)
    $local=@(Invoke-AgxGit diff --no-ext-diff --no-textconv --name-only --no-renames $base --)
    $local+=@(Invoke-AgxGit ls-files --others --exclude-standard)
    $both=@($paths | Where-Object { $local -contains $_ })
    if (!$Offline) {
        $current=[ordered]@{commit=$tip; tags=$tags; releases=$releases} | ConvertTo-Json
        if ($MarkReviewed) {
            if ($MarkReviewed -cne $tip -or !(Test-Path -LiteralPath $snapshot) -or
                (Get-Content -LiteralPath $snapshot -Raw).Trim() -cne $current.Trim()) {
                throw 'The upstream snapshot changed or is missing. Run the review again.'
            }
            Set-Content -LiteralPath $checkpoint -Value $current -Encoding utf8
            Write-Output 'Recorded the reviewed commit, tags and releases. Commit upstream.json with your review decision.'
            return
        }
    }
    $lines=@(
        '# Upstream review'
        ''
        "[$repo](https://github.com/$repo) | [Compare commits](https://github.com/$repo/compare/$base...$tip)"
        ''
        "Reviewed $base"
        "Latest $tip"
        ''
        "$count new commits, $($paths.Count) changed paths, $($both.Count) also changed in this fork."
        ''
        '## Tags and releases'
        ''
        if ($Offline) { 'Offline check. Tags and releases were not queried.' }
        else {
            foreach ($name in @('tags','releases')) {
                $old=@($before.$name)
                $now=if ($name -eq 'tags') { $tags } else { $releases }
                $newRows=@($now | Where-Object {$_ -and $old -cnotcontains $_})
                $oldRows=@($old | Where-Object {$_ -and $now -cnotcontains $_})
                if (!$newRows.Count -and !$oldRows.Count) { "- No changes to $name." }
                foreach ($row in $newRows) { '- New or updated '+$name+' entry ' + [char]96 + (ConvertTo-AgxLiteral $row) + [char]96 }
                foreach ($row in $oldRows) { '- Removed or superseded '+$name+' entry ' + [char]96 + (ConvertTo-AgxLiteral $row) + [char]96 }
            }
        }
        ''
        '## Commits'
        ''
        if ($count -eq 0) { 'No upstream commits to review.' }
        foreach ($line in @(Invoke-AgxGit log --no-show-signature --format=%H%x09%s "$base..$tip" --)) {
            $sha,$subject=$line -split "\t",2
            '- ['+$sha.Substring(0,9)+'](https://github.com/'+$repo+'/commit/'+$sha+') '+[char]96+(ConvertTo-AgxLiteral $subject)+[char]96
        }
        ''
        '## Porting candidates'
        ''
        if ($paths.Count) {
            'These suggestions use file paths. Check the actual patch and its dependencies.'
            ''
            '| Path | Changed locally too | Review |'
            '|---|---|---|'
            foreach ($path in $paths) {
                $hit=if ($both -contains $path) {'Yes'} else {'No'}
                '| '+[char]96+(ConvertTo-AgxLiteral $path)+[char]96+' | '+$hit+' | '+(Get-AgxAdvice $path)+' |'
            }
        } else { 'No upstream file changes.' }
    )
    Set-Content -LiteralPath $report -Value $lines -Encoding utf8
    if (!$Offline) {Set-Content -LiteralPath $snapshot -Value $current -Encoding utf8}
    Write-Output $lines
    Write-Output "`nReport $report"
} finally {
    Pop-Location
}
