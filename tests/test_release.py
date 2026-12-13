"""Offline checks for the two declarative packages produced by build.ps1."""

import json
from pathlib import Path
import re
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
MANUAL = "https://gemini.google.com/app"


class ReleaseTests(unittest.TestCase):
    def package(self, host, required, optional=()):
        base = DIST / host
        self.assertTrue(base.is_dir() and not base.is_symlink() and not base.is_junction())
        allowed = required | set(optional)
        directories = {parent.as_posix() for name in allowed for parent in Path(name).parents}
        files = {}
        for path in base.rglob("*"):
            name = path.relative_to(base).as_posix()
            self.assertFalse(path.is_symlink() or path.is_junction(), name)
            if path.is_dir():
                self.assertIn(name, directories)
                continue
            self.assertIn(name, allowed)
            source = ROOT / "LICENSE" if name == "LICENSE" else ROOT / "plugin" / host / name
            self.assertEqual(path.read_bytes(), source.read_bytes(), name)
            files[name] = path.read_text(encoding="utf-8")
        self.assertFalse(required - files.keys(), required - files.keys())
        return files

    def manifest(self, text, fields):
        data = json.loads(text)
        self.assertEqual(data["name"], "agx-relay")
        self.assertEqual(data["version"], "2.0.1")
        self.assertFalse(data.keys() - {"name", "version", "description"} - fields)
        return data

    def instructions(self, text, research, manual):
        # Check concrete integration markers even inside otherwise legal text files.
        self.assertNotRegex(
            text,
            r"(?i)\b(?:mcp\w*|hooks?|agx_\w+|GEMINI_COOKIE|authorization|"
            r"__Secure-\w+|playwright|selenium|curl|run_shell_command)\b|[!@]\{",
        )
        self.assertNotRegex(text.replace(MANUAL, ""), r"(?i)https?://|wss?://|googleapis\.com")
        self.assertNotRegex(text, re.escape(MANUAL) + r"[^\s.]")
        self.assertNotRegex(
            " ".join(text.split()),
            r"(?i)(?:^|[.!?]\s+)(?:please |always |automatically )?"
            r"(?:import cookies|reuse (?:a |the )?session|switch accounts|"
            r"open (?:a |the )?browser|submit (?:a |the )?(?:brief|prompt)|"
            r"send (?:a |the )?(?:brief|prompt)|call private endpoints)\b",
        )
        self.assertIn("native", research.lower())
        self.assertIn("public", research.lower())
        self.assertIn("stop", research.lower())
        self.assertNotIn(MANUAL, research)
        self.assertEqual(manual.count(MANUAL), 1)
        for word in ("review", "paste", "account", "private"):
            self.assertIn(word, manual.lower())

    def test_antigravity(self):
        research = "skills/agx-research/SKILL.md"
        manual = "skills/agx-gemini/SKILL.md"
        rules = "rules/agx-research.md"
        files = self.package(
            "antigravity", {"plugin.json", rules, research, manual}, {"assets/logo.svg", "LICENSE"}
        )
        manifest = self.manifest(
            files["plugin.json"], {"displayName", "author", "logo", "suggestedPrompts"}
        )
        if "logo" in manifest:
            self.assertEqual(manifest["logo"], "assets/logo.svg")
            self.assertIn(manifest["logo"], files)
        self.assertNotRegex(files.get("assets/logo.svg", ""), r"(?i)<script|href=|on\w+=|url\(")
        self.assertIn("search_web", files[research])
        self.assertIn("read_url_content", files[research])
        self.assertIn("Never send", files[rules])
        self.instructions(
            "\n".join(files[key] for key in ("plugin.json", rules, research, manual)),
            files[research], files[manual],
        )

    def test_gemini(self):
        research = "commands/agx-research.toml"
        manual = "commands/agx-gemini.toml"
        files = self.package(
            "gemini", {"gemini-extension.json", "GEMINI.md", research, manual, "LICENSE"}
        )
        manifest = self.manifest(files["gemini-extension.json"], {"contextFileName"})
        self.assertEqual(manifest["contextFileName"], "GEMINI.md")
        prompts = {}
        for name in (research, manual):
            cmd = tomllib.loads(files[name])
            self.assertEqual(set(cmd), {"description", "prompt"})
            self.assertEqual(cmd["prompt"].count("{{args}}"), 1)
            prompts[name] = cmd["prompt"]
        self.assertIn("Use no tools", prompts[manual])
        self.assertIn("current sign-in", files["GEMINI.md"])
        self.instructions(
            "\n".join(value for name, value in files.items() if name != "LICENSE"),
            prompts[research], prompts[manual],
        )

    def test_automatic_routing_scope(self):
        rule = (DIST / "antigravity/rules/agx-research.md").read_text("utf-8")
        policy = (ROOT / "plugin/model-routing.md").read_text("utf-8")
        for text in (rule, policy):
            self.assertIn("trigger: always_on", text)
            for key in ("agx-research", "agx-gemini", "automatically", "local", "public", "SKILL.md"):
                self.assertIn(key, text)
            self.assertNotRegex(text, r"agx_task_|agx-relay_gemini|gemini-web-off")
        self.assertIn("Graphify", policy)
        self.assertIn("tanpa browsing", policy)
        self.assertIn("Cari paper terbaru", policy)


if __name__ == "__main__":
    unittest.main()
