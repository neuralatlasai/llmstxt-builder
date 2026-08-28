"""Module entry point so the package can be run as ``python -m llmstxt_builder``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
