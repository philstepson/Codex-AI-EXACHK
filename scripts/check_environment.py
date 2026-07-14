#!/usr/bin/env python3
"""Check that the local environment can generate ExaCHK capacity reports."""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import sys
import zipfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_PACKAGES = {"pandas": "2.3", "plotly": "6.3"}


def version_at_least(installed: str, required: str) -> bool:
    """Compare the numeric portions of simple Python package versions."""
    def numeric_parts(value: str) -> tuple[int, ...]:
        parts: list[int] = []
        for part in value.split("."):
            digits = "".join(char for char in part if char.isdigit())
            if not digits:
                break
            parts.append(int(digits))
        return tuple(parts)

    return numeric_parts(installed) >= numeric_parts(required)


def check(condition: bool, message: str, failures: list[str]) -> None:
    print(f"{'PASS' if condition else 'FAIL'}  {message}")
    if not condition:
        failures.append(message)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=PROJECT_ROOT / "exachk-data")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "reports/exachk-analysis")
    args = parser.parse_args()

    failures: list[str] = []
    print("ExaCHK environment preflight")
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    managed_environment = sys.prefix != sys.base_prefix
    check(
        managed_environment,
        "a virtual environment is active (tools-311 or .venv)",
        failures,
    )
    check(
        sys.version_info >= (3, 11),
        "Python 3.11 or later is available",
        failures,
    )

    for package, required_version in REQUIRED_PACKAGES.items():
        try:
            installed_version = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            check(False, f"{package}>={required_version} is installed", failures)
            continue
        check(
            version_at_least(installed_version, required_version),
            f"{package}>={required_version} is installed (found {installed_version})",
            failures,
        )

    analyzer = PROJECT_ROOT / "scripts/exachk_analyzer.py"
    check(analyzer.is_file(), f"analyzer exists: {analyzer}", failures)

    input_dir = args.input_dir.resolve()
    archives = sorted(input_dir.glob("*.zip")) if input_dir.is_dir() else []
    check(bool(archives), f"at least one ExaCHK ZIP exists in {input_dir}", failures)
    for archive in archives:
        try:
            with zipfile.ZipFile(archive) as package:
                corrupt_member = package.testzip()
                has_outfiles = any("outfiles/" in name for name in package.namelist())
            check(corrupt_member is None, f"readable ZIP: {archive.name}", failures)
            check(has_outfiles, f"workload-capacity data found: {archive.name}", failures)
        except (OSError, zipfile.BadZipFile) as error:
            check(False, f"readable ZIP: {archive.name} ({error})", failures)

    output_parent = args.output_dir.resolve().parent
    check(
        output_parent.is_dir() and os.access(output_parent, os.W_OK),
        f"report output parent is writable: {output_parent}",
        failures,
    )

    if failures:
        print(f"\nPreflight failed: {len(failures)} issue(s).")
        print("\nRecommended setup (use one option):")
        print("  Existing pyenv environment:")
        print("    PYENV_VERSION=tools-311 python -m pip install -r requirements.txt")
        print("  New project-local virtual environment (requires Python 3.11+):")
        print("    python3.11 -m venv .venv")
        print("    .venv/bin/python -m pip install --upgrade pip")
        print("    .venv/bin/python -m pip install -r requirements.txt")
        print("    .venv/bin/python scripts/check_environment.py")
        print("\nIf Python 3.11 is unavailable, install it using your OS package manager or pyenv, then create the environment above.")
        return 1

    print("\nPreflight passed. Run scripts/exachk_analyzer.py to generate reports.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
