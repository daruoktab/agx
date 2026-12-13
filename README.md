# AGX Research

A Windows fork of [xsser/agx](https://github.com/xsser/agx) for public web research in Antigravity. Version **2.0.1** uses the host's built-in tools and keeps Gemini Apps submissions manual.

## What changed

| | Upstream AGX | Early Windows prototype | This fork's v2 plugin |
|---|---|---|---|
| Research | Gemini Web relay and local tooling | Selected a matching Gemini Web profile for each task | Antigravity searches public sources and cites them |
| Accounts | Separate Web session | Checked the host identity and managed encrypted Web profiles | Uses the current Antigravity session. No separate AGX login or credential store |
| Runtime | Python CLI, agents, hooks and MCP | Python workers with Rust checks and Windows DPAPI | Two skills and one rule. No executable, background service, hook or MCP server |
| Gemini Apps | Automated forwarding | Forwarding guarded by identity checks | A brief you review and submit yourself |

The installed ID remains `agx-relay` so an upgrade replaces the old plugin. The Windows release is built from `plugin/`. The previous runtime in `src/` and the prototype in `experiments/` remain available for comparison and regression tests. Neither is shipped in v2. The older shell installers are outside this Windows workflow.

## Install on Windows

Use PowerShell 7 with the Antigravity CLI installed. Sign in through Antigravity.

```powershell
git clone https://github.com/daruoktab/agx.git
cd agx
.\build.ps1 -Test
.\agx.ps1 status
```

For a **new installation**, run `agy plugin install .\dist\antigravity` and open a new conversation. The build also produces a separate Gemini CLI extension in `dist\gemini`. That extension uses Gemini CLI's own sign-in.

For an **existing supported installation**, run `.\migrate.ps1` to check the installed version and global rule first. If the check passes, `.\migrate.ps1 -Apply` backs up both, installs the plugin and updates the single global routing rule. It stops on unrecognized customizations. To roll back, use `.\migrate.ps1 -RestoreFrom '<backup-directory>'` with the path printed during migration. Existing session files are left untouched.

## How requests are handled

The always-on rule selects a skill by intent. You can also request a skill explicitly.

| Request | Behavior |
|---|---|
| “Find recent papers on passive cooling and compare the evidence.” | `/agx-research` searches public sources, checks dates and cites direct links. |
| “Explain how authentication works in this repo.” | Stays local. Uses the project's Graphify instructions if available. |
| “Check the latest API documentation and update this repo.” | Inspects local code, researches only the public API question, then edits and tests locally. |
| “Draft a prompt I can paste into Gemini Pro.” | `/agx-gemini` prepares a public brief and a plain link. You choose the browser account and submit it. |

Native research uses Antigravity's limits. The plugin does not pool quotas or switch accounts. If the host denies access, the instructions tell the agent to stop. Skills guide model behavior and are not an access-control boundary. Review any text before sharing it externally.

## Review upstream changes

Run this from the fork in PowerShell 7.2 or later with Git and an authenticated GitHub CLI.

```powershell
.\scripts\review-upstream.ps1
```

The command adds `xsser/agx` as `upstream` if needed, fetches its `main` branch and checks tags and GitHub releases. It leaves your working branch intact. The report in `target/upstream-review.md` lists new commits, paths changed on both sides and suggested areas to inspect. Use `-Offline` for cached commits only.

1. Compare the changes against the last decision recorded in `upstream.json`. Run `git diff (Get-Content -Raw upstream.json | ConvertFrom-Json).commit upstream/main` and `git show <commit>` to inspect specific patches.
2. Create a review branch with `git switch -c review/upstream-update`. Port relevant fixes or use `git cherry-pick -x <commit>` for a self-contained change. Keep automatic account forwarding and private Web endpoints out of the v2 packages.
3. Run `.\build.ps1 -Test`. After deciding which changes to accept or skip, run `.\scripts\review-upstream.ps1 -MarkReviewed <full-upstream-commit>` using the latest SHA from the report. This records the reviewed snapshot only if the remote is unchanged. Commit `upstream.json` with your decision.

Keep `origin` pointed at your fork. A normal `git pull --ff-only` on a tracking branch updates it from your own remote. The review command never merges, pushes or executes upstream code.

MIT license. See [LICENSE](LICENSE) for attribution.
