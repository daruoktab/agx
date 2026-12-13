"""Entry point for the isolated DPAPI-backed MCP runtime and its workers."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parents[1] / "src")]

import agx_cli
import agx_guard


if __name__ == "__main__":
    if sys.argv[1:] != ["mcp-serve"] and not (len(sys.argv) == 3 and sys.argv[1] == "_mcp-worker"):
        sys.exit(2)
    agx_cli.use_private_store(agx_guard, Path(__file__).resolve())
    sys.exit(agx_cli.main())
