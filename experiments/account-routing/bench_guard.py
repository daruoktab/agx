"""Measure profile reads on generated data only. No account, CLI or network access."""
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from timeit import repeat

import agx_guard


def reference(path, protected=False):
    raw = Path(path).read_bytes()
    state = json.loads(agx_guard.unprotect(raw, "state") if protected else raw)
    if not state["logged_in"] or not state["synced_at"] or not state["authuser"].isdecimal():
        return None
    return (sha256(state["email"].lower().encode()).hexdigest(),
            sha256(state["gaia_id"].encode()).hexdigest(), state["authuser"])


def run():
    with TemporaryDirectory(prefix="agx-bench-") as tmp:
        path = Path(tmp) / "fixture.json"
        for count in (3, 100):
            data = {"email": "example@example.invalid", "gaia_id": "fake", "synced_at": "example",
                    "logged_in": True, "authuser": "1",
                    "available_models": [{"name": f"fixture-{n}", "labels": ["a", "b", "c"]} for n in range(count)]}
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            size = path.stat().st_size
            for protected, native in ((False, agx_guard.read_profile), (True, agx_guard.read_protected_profile)):
                if protected:
                    path.write_bytes(agx_guard.protect(path.read_bytes(), "state"))
                name = str(path)
                assert reference(name, protected) == native(name)
                loops = 100 if protected else 500
                us = [median(repeat(fn, number=loops, repeat=5)) * 1_000_000 / loops
                      for fn in (lambda: reference(name, protected), lambda: native(name))]
                print(f"{size} bytes | DPAPI {protected} | Python {us[0]:.1f} us | Rust {us[1]:.1f} us | {us[0]/us[1]:.2f}x")


if __name__ == "__main__":
    run()
