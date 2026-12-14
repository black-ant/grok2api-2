#!/usr/bin/env python3
"""Guardrail: no new oversized files or classes.

Limits
  * app/**/*.py       500 lines
  * python classes    500 lines
  * app/statics/**/*.js|*.ts  500 lines
  * app/statics/**/*.css      800 lines

Known offenders are recorded in ``scripts/size_baseline.json``. The check
fails only when a file/class grows past its baselined size or a new violation
appears, so refactors can land incrementally while regressions are blocked.

Usage
  python scripts/check_size.py              # report current state
  python scripts/check_size.py --check      # exit 1 on regressions
  python scripts/check_size.py --write-baseline
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "size_baseline.json"

PY_LIMIT = 500
CLASS_LIMIT = 500
JS_LIMIT = 500
CSS_LIMIT = 800


def line_count(path: pathlib.Path) -> int:
    return len(path.read_text(encoding="utf-8", errors="replace").splitlines())


def python_violations() -> dict[str, int]:
    out: dict[str, int] = {}
    for path in sorted((ROOT / "app").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        lines = line_count(path)
        if lines > PY_LIMIT:
            out[rel] = lines
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                if span > CLASS_LIMIT:
                    out[f"{rel}::{node.name}"] = span
    return out


def frontend_violations() -> dict[str, int]:
    out: dict[str, int] = {}
    statics = ROOT / "app" / "statics"
    if not statics.is_dir():
        return out
    for path in sorted(statics.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix in {".js", ".ts"}:
            limit = JS_LIMIT
        elif suffix == ".css":
            limit = CSS_LIMIT
        else:
            continue
        lines = line_count(path)
        if lines > limit:
            out[path.relative_to(ROOT).as_posix()] = lines
    return out


def load_baseline() -> dict[str, int]:
    if not BASELINE.is_file():
        return {}
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write-baseline", action="store_true")
    args = parser.parse_args()

    violations = {**python_violations(), **frontend_violations()}

    if args.write_baseline:
        BASELINE.write_text(
            json.dumps(dict(sorted(violations.items())), indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"baseline written: {len(violations)} entries -> {BASELINE}")
        return 0

    print(f"oversized files/classes: {len(violations)}")
    for name, size in sorted(violations.items(), key=lambda kv: -kv[1]):
        print(f"  {size:6d}  {name}")

    if not args.check:
        return 0

    baseline = load_baseline()
    regressions = []
    for name, size in violations.items():
        allowed = baseline.get(name)
        if allowed is None:
            regressions.append((name, size, "new violation"))
        elif size > allowed:
            regressions.append((name, size, f"grew from {allowed}"))
    for name, size in baseline.items():
        if name not in violations and size > 0:
            print(f"note: {name} is now within limits; shrink the baseline")

    if regressions:
        print("\nregressions:")
        for name, size, why in regressions:
            print(f"  {size:6d}  {name}  ({why})")
        return 1
    print("\nno regressions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
