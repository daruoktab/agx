"""Compare CPU-only paths on synthetic incremental Gemini responses."""

import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import timeit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

with tempfile.TemporaryDirectory(dir=ROOT / "target") as home:
    os.environ["AGX_HOME"] = home
    dll = ROOT / "target/release/agx_native.dll"
    if not dll.is_file():
        raise SystemExit("Legacy benchmark requires cargo build --release --features extension-module.")
    import importlib.util
    import shutil
    # Load the legacy native library from an isolated copy.
    extension = dll.with_suffix(".pyd")
    shutil.copyfile(dll, extension)
    spec = importlib.util.spec_from_file_location("agx_native", extension)
    sys.modules["agx_native"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules["agx_native"])
    import agx_cli as ga

if ga._native is None:
    raise SystemExit("Build the Windows plugins first.")

text = "Cek kode AGX 12345. 漢字 🌱\n" * 4000
changed = text + "!"
wire = json.dumps([{"data": {"text": text[:n]}} for n in range(500, 20001, 500)], ensure_ascii=False)
chunks = [wire[i:i + 4096] for i in range(0, len(wire), 4096)]


def parse():
    parser = ga.GraphQLArrayStreamParser()
    return [frame for chunk in chunks for frame in parser.push(chunk)]


def compare(name, operation):
    def measure():
        return statistics.median(timeit.repeat(operation, number=3, repeat=5)) * 1000 / 3

    with patch.object(ga, "_native", None):
        expected = operation()
        python_ms = measure()
    if operation() != expected:
        raise RuntimeError(f"Output mismatch for {name}")
    rust_ms = measure()
    print(f"{name:15} Python {python_ms:8.3f} ms    Rust {rust_ms:8.3f} ms    {python_ms/rust_ms:5.1f}x")


compare("GraphQL frames", parse)
compare("Token estimate", lambda: ga.estimate_gemini_tokens(text))
compare("Common prefix", lambda: ga._common_prefix_len(text, changed))
