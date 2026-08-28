"""Command-line interface.

Module role
-----------
Implements plan section 30.  Subcommands map one-to-one onto pipeline phases so
an operator can run, gate and debug the same code path CI runs:

``build``     full pipeline: crawl, extract, serialize, index, validate, publish
``crawl``     acquisition and Markdown mirror only, no index generation
``validate``  re-run the gates against an already published tree
``diff``      report which pages changed relative to the recorded manifest
``inspect``   dump the PageIR of one URL -- the node-level fidelity debugger

Exit codes
----------
``0`` success, ``1`` validation/gate failure, ``2`` usage or configuration error.
Distinct codes matter: a CI job must be able to tell "the site regressed" from
"the pipeline was invoked wrongly".
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .agent import DocumentAdapter
from .config import BuilderConfig, load_config
from .errors import ConfigurationError, LlmsTxtBuilderError
from .manifest import BuildManifest
from .pipeline import Pipeline
from .telemetry import configure_logging, get_logger
from .validate import Validator

__all__ = ["main", "build_parser"]

_LOGGER = get_logger("cli")

EXIT_OK = 0
EXIT_GATE_FAILURE = 1
EXIT_USAGE = 2


def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser for every subcommand."""
    parser = argparse.ArgumentParser(
        prog="llmstxt-build",
        description="Generate an agent-consumable Markdown mirror and llms.txt index.",
    )
    parser.add_argument("--version", action="version", version=f"llmstxt-builder {__version__}")
    parser.add_argument("-c", "--config", type=Path, help="YAML or JSON configuration file")
    parser.add_argument("-o", "--output", type=str, help="output root directory (overrides config)")
    parser.add_argument("--seed", action="append", default=[], help="seed URL (repeatable)")
    parser.add_argument("--local", type=str, help="build from a local static-site directory")
    parser.add_argument("--recursive", action="store_true", help="follow in-scope links")
    parser.add_argument("--max-pages", type=int, help="hard page-count bound")
    parser.add_argument("--max-depth", type=int, help="maximum crawl depth")
    parser.add_argument("--concurrency", type=int, help="global in-flight request budget")
    parser.add_argument(
        "--browser-fallback",
        choices=("auto", "always", "never"),
        help="headless-browser policy for client-rendered pages",
    )
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--json-logs", action="store_true", help="emit machine-readable logs")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("build", help="run the full pipeline and publish artifacts")
    subparsers.add_parser("crawl", help="acquire and mirror pages without generating the index")
    subparsers.add_parser("validate", help="re-run validation gates over a published tree")
    subparsers.add_parser("diff", help="report pages that changed since the recorded manifest")
    inspect = subparsers.add_parser("inspect", help="dump the PageIR of a single URL")
    inspect.add_argument("url", help="URL or file path to inspect")
    inspect.add_argument("--nodes", action="store_true", help="include the full node tree")
    query = subparsers.add_parser("query", help="navigate the generated llms.txt like an agent")
    query.add_argument("text", help="natural-language query")
    query.add_argument("--limit", type=int, default=5, help="number of index entries to return")
    return parser


def _overrides(args: argparse.Namespace) -> dict[str, Any]:
    """Translate CLI flags into a configuration overlay."""
    overlay: dict[str, dict[str, Any]] = {}
    if args.seed:
        overlay.setdefault("input", {})["seeds"] = list(args.seed)
        overlay["input"]["mode"] = "urls"
    if args.local:
        overlay.setdefault("input", {}).update({"mode": "local", "root_dir": args.local})
    if args.recursive:
        overlay.setdefault("input", {})["recursive"] = True
    if args.max_pages is not None:
        overlay.setdefault("scope", {})["max_pages"] = args.max_pages
    if args.max_depth is not None:
        overlay.setdefault("scope", {})["max_depth"] = args.max_depth
    if args.concurrency is not None:
        overlay.setdefault("fetch", {})["concurrency"] = args.concurrency
        overlay["fetch"]["per_host_concurrency"] = min(
            args.concurrency, overlay["fetch"].get("per_host_concurrency", args.concurrency)
        )
    if args.browser_fallback:
        overlay.setdefault("fetch", {})["browser_fallback"] = args.browser_fallback
    if args.output:
        overlay.setdefault("output", {})["root"] = args.output
    if args.command == "crawl":
        overlay.setdefault("output", {})["subpath_llms_txt"] = False
    return overlay


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level, json_output=args.json_logs)

    try:
        config = load_config(args.config, overrides=_overrides(args))
    except ConfigurationError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    handlers = {
        "build": _command_build,
        "crawl": _command_build,
        "validate": _command_validate,
        "diff": _command_diff,
        "inspect": _command_inspect,
        "query": _command_query,
    }
    try:
        return handlers[args.command](config, args)
    except LlmsTxtBuilderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_GATE_FAILURE
    except KeyboardInterrupt:  # pragma: no cover - operator interrupt
        print("interrupted", file=sys.stderr)
        return EXIT_GATE_FAILURE


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def _command_build(config: BuilderConfig, _args: argparse.Namespace) -> int:
    """Run the pipeline and print a human-readable summary."""
    result = Pipeline(config).run()
    counters = result.metrics.get("counters", {})
    print(f"pages published : {len(result.pages)}")
    print(f"pages fetched   : {counters.get('pages_fetched', 0)}")
    print(f"pages reused    : {counters.get('pages_reused', 0)}")
    print(f"pages failed    : {counters.get('pages_failed', 0)}")
    print(f"nodes captured  : {counters.get('dom_nodes_captured', 0)}")
    print(f"silent drops    : {counters.get('silent_drop_count', 0)}")
    print(f"markdown bytes  : {counters.get('markdown_bytes_written', 0)}")
    print(f"artifacts       : {len(result.artifacts)} under {config.output.root}/")
    for warning in result.report.warnings[:20]:
        print(f"warning: {warning}", file=sys.stderr)
    for failure in [*result.report.failures, *result.failures][:50]:
        print(f"failure: {failure}", file=sys.stderr)
    if not result.ok:
        print("BUILD FAILED (validation gate)", file=sys.stderr)
        return EXIT_GATE_FAILURE
    print("BUILD OK")
    return EXIT_OK


def _command_validate(config: BuilderConfig, _args: argparse.Namespace) -> int:
    """Re-validate a previously published tree without refetching anything."""
    root = config.root_path
    validator = Validator(config)
    report = validator.validate_llms_txt(
        config.output.llms_txt, _read(root / config.output.llms_txt)
    )
    manifest = BuildManifest.load(root / config.output.manifest)
    missing = [
        entry.output_path
        for entry in manifest.entries.values()
        if not (config.docs_path / entry.output_path).is_file()
    ]
    for path in sorted(missing):
        report.fail(f"manifest references a missing artifact: {path}")
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return EXIT_OK if report.ok else EXIT_GATE_FAILURE


def _command_diff(config: BuilderConfig, _args: argparse.Namespace) -> int:
    """Report which pages the current manifest considers reusable."""
    manifest = BuildManifest.load(config.root_path / config.output.manifest)
    fingerprint = config.fingerprint()
    stale = sorted(
        entry.canonical_uri
        for entry in manifest.entries.values()
        if entry.config_fingerprint != fingerprint or entry.build_version != __version__
    )
    print(f"manifest entries : {len(manifest.entries)}")
    print(f"stale entries    : {len(stale)}")
    for uri in stale[:100]:
        print(f"  stale: {uri}")
    if manifest.config_fingerprint and manifest.config_fingerprint != fingerprint:
        print("configuration changed since the last build: a full rebuild is required")
    return EXIT_OK


def _command_inspect(config: BuilderConfig, args: argparse.Namespace) -> int:
    """Dump the PageIR of one URL for fidelity debugging."""
    page = asyncio.run(Pipeline(config).inspect(args.url))
    if page is None:
        print(f"could not acquire {args.url}", file=sys.stderr)
        return EXIT_GATE_FAILURE
    print(json.dumps(page.to_dict(include_nodes=args.nodes), indent=2, ensure_ascii=False, sort_keys=True))
    return EXIT_OK


def _command_query(config: BuilderConfig, args: argparse.Namespace) -> int:
    """Navigate the generated index the way an agent would."""
    adapter = DocumentAdapter(
        root=config.root_path, docs_dir=config.output.docs_dir, llms_txt=config.output.llms_txt
    )
    entries = adapter.navigate(args.text, limit=args.limit)
    if not entries:
        print("no matching index entries")
        return EXIT_OK
    for entry in entries:
        print(f"[{entry.section}] {entry.name}\n    {entry.url}\n    {entry.description}")
    return EXIT_OK


def _read(path: Path) -> str:
    """Read a UTF-8 file, returning an empty string when absent."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
