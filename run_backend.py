#!/usr/bin/env python3
"""Run the Life OS Core backend."""

from __future__ import annotations

import argparse
from pathlib import Path

from life_os_core.server import run_server


def default_repo_root() -> Path:
    path = Path(__file__).resolve()
    return path.parents[2] if len(path.parents) > 2 else Path.cwd()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Life OS Core backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--root",
        default=str(default_repo_root()),
        help="Life OS markdown repository root",
    )
    args = parser.parse_args()
    run_server(Path(args.root).resolve(), args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
