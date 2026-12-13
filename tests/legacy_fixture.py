"""Materialize legacy packages only inside a disposable offline test directory."""

import json
import shutil
import sys
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

if not os.environ.get("AGX_HOME"):
    raise RuntimeError("Set an isolated test profile first.")
import mcp_relay_agent as relay
from pack import MODULES


def bundle_runtime(plugin: Path) -> None:
    runtime = plugin / "runtime"
    runtime.mkdir()
    for name in MODULES:
        shutil.copyfile(ROOT / "src" / name, runtime / name)
    shutil.copyfile(ROOT / "target/release/agx_native.dll", runtime / "agx_native.pyd")
    shutil.copyfile(ROOT / "LICENSE", plugin / "LICENSE")


def build_gemini(plugin: Path) -> None:
    plugin.mkdir()
    manifest = {
        "name": relay.PLUGIN_NAME,
        "version": relay.PLUGIN_VERSION,
        "description": "Use AGX to send prompts to Gemini Web and track tasks over MCP.",
        "mcpServers": {
            "agx": {
                "command": sys.executable,
                "args": ["-I", "-X", "utf8", "-B", "${extensionPath}/runtime/agx_cli.py", "mcp-serve"],
            }
        },
    }
    (plugin / "gemini-extension.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (plugin / "commands").mkdir()
    for command in (ROOT / "tests/legacy-commands").glob("*.toml"):
        shutil.copyfile(command, plugin / "commands" / command.name)


def make_fixture(parent: Path) -> None:
    if (parent.resolve().parent != (ROOT / "target").resolve() or
            not parent.name.startswith("agx test ") or (parent / "fixtures").exists()):
        raise RuntimeError("Expected an empty disposable test home.")
    dist = parent / "fixtures"
    dist.mkdir()
    relay.materialize_antigravity_plugin(
        dist / "antigravity", state={}, runtime_entry="${PLUGIN_ROOT}/runtime/agx_cli.py"
    )
    build_gemini(dist / "gemini")
    for name in ("antigravity", "gemini"):
        bundle_runtime(dist / name)


if __name__ == "__main__":
    make_fixture(Path(os.environ["AGX_HOME"]))
