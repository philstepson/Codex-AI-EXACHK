from __future__ import annotations

import sys

from scripts.exachk_analyzer import main as script_main


def main(argv: list[str] | None = None) -> int:
    original_argv = sys.argv
    if argv is not None:
        sys.argv = [original_argv[0], *argv]
    try:
        script_main()
    finally:
        sys.argv = original_argv
    return 0
