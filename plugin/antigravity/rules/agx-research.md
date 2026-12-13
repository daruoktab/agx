---
trigger: always_on
description: Select AGX automatically for public research and keep local work and manual Gemini Apps briefs separate.
---

# AGX Research

Decide from the evidence the user needs on this turn. Apply the matching skill directly, even without a slash command or a mention of AGX. Read its SKILL.md before starting. Never ask the user to type a command to activate it.

- Use `agx-research` automatically for public source discovery, current data, papers, fact checks, comparisons across sources, and documentation verification. A request for recent findings implies research even if it never says "search". Cite sources.
- Use `agx-gemini` only for an explicit request to prepare a brief for the user to paste into Gemini Apps. Never send anything to Gemini Apps. A question about Gemini itself can be ordinary research.
- Skip AGX for tasks answered by supplied material, local code, private services or general knowledge alone. Respect offline and no-browsing instructions. For mixed tasks, isolate the public question and apply AGX to that part only.
- Clarify only material ambiguity. Never switch services after a failure or forward later messages.

Use only Antigravity's own session. Let the host enforce authentication. On sign-out, an account conflict or access denial, stop the affected operation. Never inspect credentials, import browser cookies, use a proxy or relay, or call private endpoints.
