"""Exercise the upstream reviewer without network access or real Git identities."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("pwsh") and shutil.which("git"), "Requires PowerShell 7 and Git")
class UpstreamReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Keep the offline fixture independent of caller repositories, hooks and identities.
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.script = self.root / "scripts/review-upstream.ps1"
        self.script.parent.mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / self.script.name, self.script)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Review fixture")
        self.git("config", "user.email", "review@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        self.readme = self.root / "README.md"
        self.readme.write_text("shared\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-qm", "shared base")
        self.base = self.git("rev-parse", "HEAD")
        self.checkpoint = self.root / "upstream.json"
        self.checkpoint.write_text(json.dumps({"commit": self.base, "tags": [], "releases": []}), encoding="utf-8")
        self.git("update-ref", "refs/remotes/upstream/main", self.base)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True).strip()

    def run_review(self, check=True):
        return subprocess.run(["pwsh", "-NoProfile", "-File", str(self.script), "-Offline"],
                              cwd=self.root, env=self.env, capture_output=True, text=True, check=check, timeout=30)

    def test_changes_do_not_modify_branch_or_checkpoint(self):
        self.git("switch", "-qc", "other")
        self.readme.write_text("upstream\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src/mcp_server.py").write_text("raise RuntimeError()\n", encoding="utf-8")
        self.git("add", "README.md", "src")
        self.git("commit", "-qm", "review <script> and relay")
        self.git("update-ref", "refs/remotes/upstream/main", "HEAD")
        self.git("switch", "-q", "main")
        self.readme.write_text("fork changes\n", encoding="utf-8")
        result = self.run_review()
        report = (self.root / "target/upstream-review.md").read_text(encoding="utf-8")
        self.assertIn("2 changed paths, 1 also changed", result.stdout)
        self.assertIn("Review manually for security fixes", report)
        self.assertIn("README.md" + chr(96) + " | Yes", report)
        self.assertNotIn("<script>", report)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.readme.read_text(encoding="utf-8"), "fork changes\n")
        self.assertEqual(json.loads(self.checkpoint.read_text())["commit"], self.base)
        self.assertFalse((self.root / "src/mcp_server.py").exists())

    def test_empty_update_and_invalid_checkpoint(self):
        self.assertIn("0 new commits", self.run_review().stdout)
        self.checkpoint.write_text('{"commit":"--help"}', encoding="utf-8")
        self.assertNotEqual(self.run_review(check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
