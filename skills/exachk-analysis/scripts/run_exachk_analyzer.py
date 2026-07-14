#!/usr/bin/env python3
"""Run the repo-local ExaCHK analyzer from the skill wrapper."""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[3]
    preflight = subprocess.run(
        [sys.executable, str(repo_root / "scripts/check_environment.py")],
        cwd=repo_root,
        check=False,
    )
    if preflight.returncode:
        return preflight.returncode
    sys.path.insert(0, str(repo_root))
    runpy.run_module("exachk_analyzer", run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
