"""Typed configuration contract, defaults and loader.

Module role
-----------
Implements plan section 31.  Configuration is an immutable, fully typed tree of
frozen dataclasses.  It is validated once at load time and then treated as a
constant for the remainder of the run, which makes the *configuration
fingerprint* a legitimate component of build identity (plan section 19).

Loading precedence
------------------
``defaults`` < ``file (YAML or JSON)`` < ``explicit overrides``.
YAML is used when :mod:`yaml` is importable; otherwise the same file is parsed
as JSON, so the package has no hard third-party dependency.

Rationale for frozen dataclasses over a dict
--------------------------------------------
* Typos become load-time errors rather than silent behaviour changes.
* ``mypy --strict`` can verify every consumer.
* Hashability gives a stable fingerprint without defensive copying.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, TypeVar

from .errors import ConfigurationError
from .hashing import fingerprint_mapping

try:  # pragma: no cover - dependency-dependent import
    import regex as _regex_engine  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    import re as _regex_engine  # type: ignore[no-redef]

__all__ = [
    "BuilderConfig",
    "InputConfig",
    "ScopeConfig",
    "FetchConfig",
    "ExtractConfig",
    "NormalizeConfig",
    "OutputConfig",
    "ValidationConfig",
    "SiteConfig",
    "ObservabilityConfig",
    "TextRule",
    "compile_pattern",
    "load_config",
]

T = TypeVar("T")

#: Query parameters that are advertising/session noise on effectively every CMS.
#: They are removed under the ``explicit`` policy; genuine content parameters
#: survive, because deleting all query strings destroys real page identity
#: (plan section 5.3).
DEFAULT_TRACKING_PARAMETERS: tuple[str, ...] = (
    "fbclid",
    "gclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "msclkid",
    "ref_src",
    "utm_campaign",
    "utm_content",
    "utm_id",
    "utm_medium",
    "utm_source",
    "utm_term",
    "yclid",
)

#: llms.txt sections whose members are secondary for an agent (plan section 17).
DEFAULT_OPTIONAL_PATTERNS: tuple[str, ...] = (
    r"/legal(/|$)",
    r"/privacy(/|$)",
    r"/terms(/|$)",
    r"/cookie",
    r"/imprint",
    r"/archive(/|$)",
)


def compile_pattern(pattern: str, *, ignore_case: bool = False) -> Any:
    """Compile ``pattern`` with the richest available regex engine.

    Uses the third-party :mod:`regex` package when installed (it supports the
    bounded fuzzy syntax described in plan section 13.1) and falls back to the
    standard library :mod:`re` otherwise.
    """
    flags = _regex_engine.IGNORECASE if ignore_case else 0
    try:
        return _regex_engine.compile(pattern, flags)
    except Exception as exc:  # pragma: no cover - depends on user input
        raise ConfigurationError("invalid regular expression", pattern=pattern, reason=str(exc)) from exc


@dataclass(frozen=True, slots=True)
class TextRule:
    """One deterministic text-normalisation rule (plan section 13).

    Rules are applied in declaration order to *text node payloads only*; they
    never touch structural markup, and they must not be used to delete content.
    """

    pattern: str
    replacement: str = ""
    ignore_case: bool = False
    name: str = ""

    def compiled(self) -> Any:
        """Return the compiled pattern for this rule."""
        return compile_pattern(self.pattern, ignore_case=self.ignore_case)


@dataclass(frozen=True, slots=True)
class InputConfig:
    """Where pages come from (plan section 1, input modes)."""

    mode: str = "urls"
    seeds: tuple[str, ...] = ()
    recursive: bool = False
    root_dir: str = ""
    base_url: str = ""
    include_globs: tuple[str, ...] = ("**/*.html", "**/*.htm", "**/*.md")
    #: Directories never descended into when enumerating a local tree.
    exclude_dirs: tuple[str, ...] = (".git", "node_modules", ".venv", "__pycache__", "dist", "build")

    def validate(self) -> None:
        """Raise :class:`ConfigurationError` when the input contract is unusable."""
        if self.mode not in {"urls", "local"}:
            raise ConfigurationError("input.mode must be 'urls' or 'local'", mode=self.mode)
        if self.mode == "urls" and not self.seeds:
            raise ConfigurationError("input.seeds must be non-empty in 'urls' mode")
        if self.mode == "local" and not self.root_dir:
            raise ConfigurationError("input.root_dir is required in 'local' mode")


@dataclass(frozen=True, slots=True)
class ScopeConfig:
    """Bounded crawl policy (plan section 5.4, invariant INV-14)."""

    allowed_schemes: tuple[str, ...] = ("https", "http", "file")
    allowed_hosts: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    deny_patterns: tuple[str, ...] = ()
    max_depth: int | None = 3
    max_pages: int = 100_000
    follow_subdomains: bool = False
    obey_robots_txt: bool = True
    seed_hosts_are_allowed: bool = True

    def validate(self) -> None:
        """Validate numeric bounds and pattern syntax."""
        if self.max_pages <= 0:
            raise ConfigurationError("scope.max_pages must be positive", value=self.max_pages)
        if self.max_depth is not None and self.max_depth < 0:
            raise ConfigurationError("scope.max_depth must be >= 0", value=self.max_depth)
        for pattern in self.deny_patterns:
            compile_pattern(pattern)


@dataclass(frozen=True, slots=True)
class FetchConfig:
    """Acquisition policy (plan section 6).

    ``browser_fallback`` is tri-state on purpose: browser-*first* crawling is an
    explicit anti-pattern at 90K pages (plan section 21).
    """

    concurrency: int = 32
    per_host_concurrency: int = 8
    timeout_seconds: float = 30.0
    browser_fallback: str = "auto"
    conditional_requests: bool = True
    max_retries: int = 3
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0
    request_delay_seconds: float = 0.0
    max_response_bytes: int = 32 * 1024 * 1024
    user_agent: str = "llmstxt-builder/1.0 (+https://llmstxt.org)"
    http2: bool = True
    verify_tls: bool = True
    cache_dir: str = ".llmstxt-cache"
    #: Concurrent headless-browser contexts.  Deliberately much smaller than
    #: ``concurrency``: a browser context costs orders of magnitude more memory
    #: than a socket, so the HTTP bound is the wrong bound for Tier C.
    browser_concurrency: int = 4
    browser_wait_until: str = "networkidle"
    browser_timeout_seconds: float = 30.0
    sufficiency_min_text_chars: int = 200

    def validate(self) -> None:
        """Validate concurrency, timeout and fallback mode."""
        if self.browser_fallback not in {"auto", "always", "never"}:
            raise ConfigurationError(
                "fetch.browser_fallback must be auto|always|never", value=self.browser_fallback
            )
        if self.concurrency <= 0 or self.per_host_concurrency <= 0:
            raise ConfigurationError("fetch concurrency values must be positive")
        if self.per_host_concurrency > self.concurrency:
            raise ConfigurationError(
                "fetch.per_host_concurrency must not exceed fetch.concurrency",
                per_host=self.per_host_concurrency,
                total=self.concurrency,
            )
        if self.timeout_seconds <= 0:
            raise ConfigurationError("fetch.timeout_seconds must be positive")
        if self.browser_concurrency <= 0:
            raise ConfigurationError("fetch.browser_concurrency must be positive")


@dataclass(frozen=True, slots=True)
class ExtractConfig:
    """Extraction policy (plan sections 8-12)."""

    preserve_boilerplate: bool = True
    preserve_unknown_tags: bool = True
    preserve_raw_fallback: bool = True
    structured_data: bool = True
    media_metadata: bool = True
    parser_profile: str = "auto"
    emit_human_media_markdown: bool = True
    max_dom_nodes: int = 2_000_000
    reject_tags: tuple[str, ...] = ()
    max_raw_fragment_chars: int = 20_000

    def validate(self) -> None:
        """Validate the parser profile selector."""
        if self.parser_profile not in {"auto", "lxml", "stdlib"}:
            raise ConfigurationError(
                "extract.parser_profile must be auto|lxml|stdlib", value=self.parser_profile
            )


@dataclass(frozen=True, slots=True)
class NormalizeConfig:
    """URL and text normalisation policy (plan sections 5.3 and 13)."""

    query_parameter_policy: str = "explicit"
    allowed_query_params: tuple[str, ...] = ()
    drop_query_params: tuple[str, ...] = DEFAULT_TRACKING_PARAMETERS
    #: ``preserve`` is the default because the canonical form is also the form
    #: the fetcher requests: rewriting ``/p`` to ``/p/`` would change what is
    #: actually fetched, and a non-trivial number of servers treat the two as
    #: different resources.  ``canonical``/``strip`` merge the two identities and
    #: are the right choice for sites known to redirect between them.
    trailing_slash_policy: str = "preserve"
    strip_fragment: bool = True
    unicode_form: str = "NFC"
    collapse_whitespace: bool = True
    text_rules: tuple[TextRule, ...] = ()
    near_duplicate_detection: bool = True
    near_duplicate_distance: int = 3

    def validate(self) -> None:
        """Validate enumerated policies and rule syntax."""
        if self.query_parameter_policy not in {"explicit", "keep_all", "drop_all"}:
            raise ConfigurationError(
                "normalize.query_parameter_policy must be explicit|keep_all|drop_all",
                value=self.query_parameter_policy,
            )
        if self.trailing_slash_policy not in {"canonical", "strip", "preserve"}:
            raise ConfigurationError(
                "normalize.trailing_slash_policy must be canonical|strip|preserve",
                value=self.trailing_slash_policy,
            )
        if self.unicode_form not in {"NFC", "NFD", "NFKC", "NFKD"}:
            raise ConfigurationError("normalize.unicode_form is not a Unicode form")
        for rule in self.text_rules:
            rule.compiled()


@dataclass(frozen=True, slots=True)
class OutputConfig:
    """Artifact layout policy (plan sections 15-17)."""

    #: Rendering profile for the published Markdown.
    #:
    #: ``agent`` (default)
    #:     Model-input-first: the smallest set of high-signal tokens that still
    #:     represents every captured node.  Build telemetry, machine-duplicate
    #:     blocks and verbatim raw payloads are replaced by compact, labelled
    #:     references.  Measured on a real publisher page, this is the difference
    #:     between 13% and ~80% of the file being actual content.
    #: ``fidelity``
    #:     Archival: every raw fragment verbatim, the full link map and the
    #:     loss-accounting ledger inline.  Use it to prove preservation, to diff
    #:     extraction changes, or to keep a byte-complete copy.
    #:
    #: Both profiles emit one element per captured content node, so the parity
    #: and accounting gates are identical either way -- the profile changes
    #: verbosity, never coverage.
    profile: str = "agent"
    root: str = "dist"
    docs_dir: str = "docs"
    #: Origin the *generated Markdown* will be served from.  Distinct from
    #: ``input.base_url``, which identifies the *source* pages: a site may be
    #: crawled at one origin and its mirror published at another.  Empty emits
    #: repository-relative links, which resolve inside ``dist/`` and when the
    #: directory is served statically.
    public_base_url: str = ""
    llms_txt: str = "llms.txt"
    link_map: str = "link-map.json"
    manifest: str = "build-manifest.json"
    report: str = "build-report.json"
    path_layout: str = "directory"
    max_path_component: int = 96
    include_front_matter: bool = True
    include_diagnostics: bool = True
    include_link_section: bool = True
    subpath_llms_txt: bool = True
    subpath_link_threshold: int = 200
    #: Size at which the root index *tries* to spill a section into a subpath
    #: file.  It is not a hard cap: when a section has no common path prefix
    #: there is nowhere spec-conformant to spill it to, and every entry is listed
    #: instead.  Dropping links would make the index silently incomplete.
    max_links_per_section: int = 200

    def validate(self) -> None:
        """Validate the layout policy and path bounds."""
        if self.profile not in {"agent", "fidelity"}:
            raise ConfigurationError("output.profile must be agent|fidelity", value=self.profile)
        if self.path_layout not in {"directory", "flat"}:
            raise ConfigurationError(
                "output.path_layout must be directory|flat", value=self.path_layout
            )
        if self.max_path_component < 16:
            raise ConfigurationError("output.max_path_component must be >= 16")


@dataclass(frozen=True, slots=True)
class ValidationConfig:
    """Build gate policy (plan sections 23-24)."""

    fail_on_silent_drop: bool = True
    fail_on_broken_internal_link: bool = True
    fail_on_path_collision: bool = True
    fail_on_parity_mismatch: bool = True
    deterministic: bool = True
    determinism_sample: int = 8
    require_llms_txt_h1: bool = True
    #: Fail when the generated file carries no content-rights statement.
    #:
    #: Off by default because this is a *publisher* policy, not a property of the
    #: format: a generic mirror of a docs site has no rights position to state.
    #: **Turn it on for any published corporate property.** Where it applies it is
    #: not advisory -- silence about rights is read as the permissive answer, so a
    #: file without the statement is incomplete rather than merely terse.
    require_content_rights: bool = False
    #: Check the generated file against Webflow's native upload limits (UTF-8,
    #: under 100 KB) and reject the staging domain as a verification target.
    webflow_constraints: bool = False
    #: The URL the file will actually be served from, when known.  Supplying it
    #: catches the most common false pass: verifying against ``*.webflow.io``,
    #: where Webflow does not serve llms.txt at all.
    published_url: str = ""


@dataclass(frozen=True, slots=True)
class SiteConfig:
    """Human-authored framing for the generated ``llms.txt`` (plan section 17)."""

    title: str = ""
    summary: str = ""
    notes: tuple[str, ...] = ()
    #: Explicit content-rights statement emitted into the file's prose section.
    #: Publishing without one leaves the position to be inferred, and the
    #: inference readers make is the permissive one -- so an empty value is a
    #: build failure when ``validation.require_content_rights`` is on.  The
    #: wording belongs to whoever owns rights for the property, not to this tool.
    content_rights: str = ""
    section_order: tuple[str, ...] = ()
    optional_patterns: tuple[str, ...] = DEFAULT_OPTIONAL_PATTERNS


@dataclass(frozen=True, slots=True)
class ObservabilityConfig:
    """Logging and metric emission policy (plan section 32)."""

    log_level: str = "INFO"
    json_logs: bool = False
    progress_every: int = 50


@dataclass(frozen=True, slots=True)
class BuilderConfig:
    """Root configuration object handed to :class:`~llmstxt_builder.pipeline.Pipeline`."""

    input: InputConfig = field(default_factory=InputConfig)
    scope: ScopeConfig = field(default_factory=ScopeConfig)
    fetch: FetchConfig = field(default_factory=FetchConfig)
    extract: ExtractConfig = field(default_factory=ExtractConfig)
    normalize: NormalizeConfig = field(default_factory=NormalizeConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    site: SiteConfig = field(default_factory=SiteConfig)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)

    # -- lifecycle --------------------------------------------------------- #

    def validate(self) -> BuilderConfig:
        """Validate every section and return ``self`` for chaining."""
        for section in (
            self.input,
            self.scope,
            self.fetch,
            self.extract,
            self.normalize,
            self.output,
        ):
            validator = getattr(section, "validate", None)
            if validator is not None:
                validator()
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return the full configuration as a deterministic mapping."""
        return _dataclass_to_dict(self)

    def fingerprint(self) -> str:
        """Return a digest binding artifacts to the configuration that made them.

        Observability settings are excluded: log verbosity must not invalidate
        an incremental build.
        """
        payload = self.to_dict()
        payload.pop("observability", None)
        return fingerprint_mapping(payload)

    @property
    def root_path(self) -> Path:
        """Absolute-ish output root as a :class:`~pathlib.Path`."""
        return Path(self.output.root)

    @property
    def docs_path(self) -> Path:
        """Directory holding the recursive Markdown mirror."""
        return self.root_path / self.output.docs_dir

    # -- construction ------------------------------------------------------ #

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> BuilderConfig:
        """Build a configuration from a nested mapping, rejecting unknown keys."""
        return _build_dataclass(cls, payload, path="")


# --------------------------------------------------------------------------- #
# Loader
# --------------------------------------------------------------------------- #


def load_config(
    path: str | Path | None = None, *, overrides: Mapping[str, Any] | None = None
) -> BuilderConfig:
    """Load, merge and validate a configuration.

    Parameters
    ----------
    path:
        YAML or JSON file.  ``None`` yields the built-in defaults.
    overrides:
        Nested mapping merged over the file contents (CLI flags).

    Raises
    ------
    ConfigurationError
        If the document cannot be parsed or contains unknown/ill-typed keys.
    """
    payload: dict[str, Any] = {}
    if path is not None:
        document = Path(path)
        if not document.is_file():
            raise ConfigurationError("configuration file not found", path=str(document))
        raw = document.read_text(encoding="utf-8")
        payload = _parse_document(raw, document)
    if overrides:
        payload = _deep_merge(payload, overrides)
    return BuilderConfig.from_mapping(payload).validate()


def _parse_document(raw: str, document: Path) -> dict[str, Any]:
    """Parse ``raw`` as YAML when available, else as JSON."""
    try:  # pragma: no cover - dependency-dependent branch
        import yaml  # type: ignore[import-untyped]

        parsed = yaml.safe_load(raw)
    except ImportError:  # pragma: no cover
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigurationError(
                "PyYAML is unavailable and the file is not valid JSON",
                path=str(document),
                reason=str(exc),
            ) from exc
    except Exception as exc:  # pragma: no cover - malformed YAML
        raise ConfigurationError(
            "configuration file is not valid YAML", path=str(document), reason=str(exc)
        ) from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, Mapping):
        raise ConfigurationError("configuration root must be a mapping", path=str(document))
    return dict(parsed)


def _deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``base`` merged with ``overlay``; nested mappings merge recursively."""
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _build_dataclass(target: type[T], payload: Mapping[str, Any], *, path: str) -> T:
    """Recursively instantiate a frozen dataclass tree from a mapping."""
    if not is_dataclass(target):  # pragma: no cover - defensive
        raise ConfigurationError("target is not a dataclass", target=str(target))
    known = {item.name: item for item in fields(target)}
    unknown = sorted(set(payload) - set(known))
    if unknown:
        raise ConfigurationError(
            "unknown configuration key(s)", section=path or "<root>", keys=unknown
        )
    kwargs: dict[str, Any] = {}
    for name, spec in known.items():
        if name not in payload:
            continue
        value = payload[name]
        child_path = f"{path}.{name}" if path else name
        kwargs[name] = _coerce(spec.type, value, path=child_path)
    try:
        return target(**kwargs)  # type: ignore[return-value]
    except TypeError as exc:  # pragma: no cover - defensive
        raise ConfigurationError("could not construct configuration section", section=path) from exc


def _coerce(annotation: Any, value: Any, *, path: str) -> Any:
    """Coerce a raw configuration value to its declared type."""
    text = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
    if "TextRule" in text:
        items = _as_sequence(value, path)
        return tuple(
            TextRule(**_require_mapping(item, path)) if isinstance(item, Mapping) else TextRule(str(item))
            for item in items
        )
    if text.startswith("tuple") or "tuple[" in text:
        return tuple(_as_sequence(value, path))
    if "|" in text and "None" in text and value is None:
        return None
    if text.startswith("int") and not isinstance(value, bool):
        return int(value)
    if text.startswith("float"):
        return float(value)
    if text.startswith("bool"):
        return bool(value)
    if text.startswith("str"):
        return str(value)
    if isinstance(value, Mapping):
        nested = globals().get(text)
        if nested is not None and is_dataclass(nested):
            return _build_dataclass(nested, value, path=path)
    return value


def _as_sequence(value: Any, path: str) -> Sequence[Any]:
    """Return ``value`` as a sequence, rejecting scalars and strings."""
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ConfigurationError("expected a list", section=path, value=repr(value))
    return value


def _require_mapping(value: Any, path: str) -> dict[str, Any]:
    """Return ``value`` as a plain dict or raise."""
    if not isinstance(value, Mapping):
        raise ConfigurationError("expected a mapping", section=path, value=repr(value))
    return dict(value)


def _dataclass_to_dict(value: Any) -> Any:
    """Convert a frozen dataclass tree into sorted plain data."""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _dataclass_to_dict(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _dataclass_to_dict(item) for key, item in sorted(value.items())}
    if isinstance(value, list | tuple):
        return [_dataclass_to_dict(item) for item in value]
    return value
