"""Verify and stage the Windows PowerShell component closure for the native test."""

import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[4] / "scripts/v2_p14")]

from r15_trust import ASSEMBLIES, canonical, installation, require, stage_modules


def verify(root):
    root = canonical(root)
    native = installation(os.environ)
    modules = stage_modules(native, root / "module-store")
    require(native.valid() and modules.valid())
    return {
        "shell_digest": native.shell.digest,
        "engine_digests": [item.digest for item in native.engine.values()],
        "assembly_digests": [modules.assemblies[name].digest for name in ASSEMBLIES],
        "store_digests": [member.digest for name in ASSEMBLIES for member in modules.files[name].values()],
    }


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2 or sys.platform != "win32":
            raise ValueError("Invalid fixture invocation")
        print(json.dumps(verify(Path(sys.argv[1])), ensure_ascii=True, separators=(",", ":")))
    except Exception:
        sys.exit("R17 trust verification failed")
