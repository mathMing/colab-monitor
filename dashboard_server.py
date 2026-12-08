#!/usr/bin/env python3
"""Compatibility shim launching the cross-platform Colab Monitor in web mode."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from colab_monitor.app import main as _app_main


def main() -> int:
    argv = ["--web", "--no-browser", *sys.argv[1:]]
    return _app_main(argv)


if __name__ == "__main__":
    sys.exit(main())
