"""Compatibility entry point. Release packaging never imports the legacy runtime."""
from pathlib import Path
import shutil
import subprocess
import sys

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    shell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if not shell:
        sys.exit("PowerShell is required for the Windows package.")
    sys.exit(subprocess.call([shell, "-NoProfile", "-File", str(root / "build.ps1"), "-Test"], cwd=root))
