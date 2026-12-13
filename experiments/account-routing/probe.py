"""Private child of follow_host. Return only identity fingerprints to the adapter."""
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parents[1] / "src")]

import agx_guard
import agx_cli


def probe():
    agx_cli.use_private_store(agx_guard, ROOT / "private_runtime.py")
    state = agx_cli.perform_sync(cookie_file=Path(sys.argv[1]), authuser_override=sys.argv[2],
                                 quiet=True, persist=False)
    owner = agx_guard.email_id(state.get("email", ""))
    gaia = state.get("gaia_id", "")
    slot = state.get("authuser", "")
    if owner and state.get("logged_in") is True and slot == sys.argv[2]:
        return owner, hashlib.sha256(gaia.encode()).hexdigest() if gaia else "", slot
    return None


if __name__ == "__main__":
    try:
        identity = probe()
    except Exception:
        # Keep remote diagnostics and exception values out of the protocol.
        identity = None
    print(json.dumps(identity))
