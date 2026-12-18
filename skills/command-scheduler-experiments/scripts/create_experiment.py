#!/usr/bin/env python3
"""Copy a solver adapter that remains usable independently of this skill."""

from __future__ import annotations

import argparse
import ast
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--name", help="Experiment label; defaults to output stem")
    parser.add_argument(
        "--scheduler-root", type=Path,
        default=Path("/home/caiyujie/Maxsat/command_scheduler"),
    )
    args = parser.parse_args()
    template = Path(__file__).resolve().parents[1] / "assets" / "experiment.py"
    content = template.read_text(encoding="utf-8")
    content = content.replace('EXPERIMENT_NAME = "generic"',
                              f"EXPERIMENT_NAME = {args.name or args.output.stem!r}", 1)
    content = content.replace(
        'DEFAULT_SCHEDULER_ROOT = "/home/caiyujie/Maxsat/command_scheduler"',
        f"DEFAULT_SCHEDULER_ROOT = {str(args.scheduler_root.expanduser().resolve())!r}", 1,
    )
    ast.parse(content)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(content)
    except FileExistsError:
        parser.error(f"refusing to overwrite {args.output}")
    args.output.chmod(0o755)
    print(args.output.resolve())


if __name__ == "__main__":
    main()
