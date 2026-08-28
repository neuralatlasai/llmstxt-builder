"""URL canonicalization, scope enforcement and deterministic output-path mapping.

Module role
-----------
Implements plan sections 5.3 (canonicalization), 5.4 (scope guard) and 16
(recursive ``docs/`` mapping).

Why canonicalization runs *before* the visited set
--------------------------------------------------
The visited set is the only thing standing between a bounded crawl and an
unbounded one.  If ``https://Example.com/a`` and ``https://example.com/a/``
enter it as distinct strings, a site with case-varying or slash-varying internal
links becomes an infinite frontier.  Canonicalization is therefore mandatory on
the insertion path, not an optimisation (invariant INV-01).

Explicit non-goal
-----------------
Query strings are *not* globally deleted.  On countless real sites the query is
the page identity (``?id=42``, ``?page=3``); deleting it silently merges
distinct pages.  Filtering is policy-driven and defaults to removing only
well-known tracking parameters.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from .config import NormalizeConfig, OutputConfig, ScopeConfig, compile_pattern
from .hashing import short_digest, stable_digest

__all__ = [
    "canonicalize_url",
    "resolve_url",
    "page_id_for",
    "host_of",
    "ScopeDecision",
    "ScopePolicy",
    "RobotsRegistry",
    "RobotsRules",
    "OutputPathMapper",
]

#: Characters that are unreserved in RFC 3986 and therefore never percent-encoded.
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)

#: Characters that are legal in a path but must survive re-quoting untouched.
_PATH_SAFE = "/-._~!$&'()*+,;=:@"

#: Default ports removed during canonicalization.
_DEFAULT_PORTS = {"http": "80", "https": "443", "ftp": "21"}

#: File extensions treated as "already a document" by the directory layout.
_DOCUMENT_EXTENSIONS = frozenset(
    {".html", ".htm", ".xhtml", ".php", ".asp", ".aspx", ".jsp", ".md", ".txt"}
)

#: Stems that name a directory's own document rather than a child of it.
_DIRECTORY_INDEX_NAMES = frozenset({"", "index", "readme", "default"})

#: Windows device names that cannot be used as path components.
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)

#: Characters illegal in a path component on at least one supported platform.
_ILLEGAL_PATH_CHARS = '<>:"/\\|?*'


# --------------------------------------------------------------------------- #
# Canonicalization
# --------------------------------------------------------------------------- #


def resolve_url(base: str, href: str) -> str:
    """Resolve ``href`` against ``base``, tolerating malformed input.

    Returns an empty string for non-navigational references
    (``javascript:``, ``mailto:``, ``#fragment-only``, empty).
    """
    candidate = (href or "").strip()
    if not candidate or candidate.startswith("#"):
        return ""
    lowered = candidate.lower()
    if lowered.startswith(("javascript:", "mailto:", "tel:", "data:", "about:", "sms:")):
        return ""
    try:
        return urljoin(base, candidate) if base else candidate
    except ValueError:  # pragma: no cover - urljoin is extremely tolerant
        return ""


def canonicalize_url(url: str, policy: NormalizeConfig, *, base: str = "") -> str:
    """Return the canonical identity of ``url`` under ``policy``.

    The transformation pipeline is, in order: resolution against ``base``,
    scheme/host case folding, IDNA encoding, default-port removal, percent-encoding
    normalisation, dot-segment removal, trailing-slash policy, query filtering and
    fragment handling.

    The function is idempotent: ``f(f(u)) == f(u)`` for every input, which is what
    makes it safe to call on both frontier insertion and post-fetch reconciliation.
    """
    raw = resolve_url(base, url) if base else (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()

    netloc = _canonical_netloc(parts.netloc, scheme)
    path = _normalize_percent_encoding(parts.path, safe=_PATH_SAFE)
    path = posixpath.normpath(path) if path else ""
    if path in {".", ""}:
        path = "/" if netloc else ""
    elif parts.path.endswith("/") and not path.endswith("/"):
        path = f"{path}/"
    path = _apply_trailing_slash_policy(path, policy.trailing_slash_policy)

    query = _filter_query(parts.query, policy)
    fragment = "" if policy.strip_fragment else parts.fragment
    return urlunsplit((scheme, netloc, path, query, fragment))


def _canonical_netloc(netloc: str, scheme: str) -> str:
    """Lower-case the host, apply IDNA and strip the default port."""
    if not netloc:
        return ""
    userinfo, _, hostport = netloc.rpartition("@")
    if hostport.startswith("["):  # IPv6 literal
        host, _, port = hostport.partition("]")
        host, port = f"{host}]", port.lstrip(":")
    else:
        host, _, port = hostport.partition(":")
    host = host.lower().rstrip(".")
    if host and not host.startswith("["):
        try:
            host = host.encode("idna").decode("ascii")
        except (UnicodeError, UnicodeDecodeError):
            host = unicodedata.normalize("NFC", host)
    if port and port == _DEFAULT_PORTS.get(scheme):
        port = ""
    authority = f"{host}:{port}" if port else host
    return f"{userinfo}@{authority}" if userinfo else authority


def _normalize_percent_encoding(value: str, *, safe: str) -> str:
    """Normalise percent-triplets without altering the decoded byte sequence.

    Percent-triplets are upper-cased and decoded only when the decoded octet is
    an unreserved character; everything else is re-encoded consistently.  This is
    lossless, unlike a naive ``quote(unquote(value))`` round-trip.
    """
    if not value:
        return value
    decoded_chars: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "%" and index + 2 < length and _is_hex(value[index + 1 : index + 3]):
            octet = value[index + 1 : index + 3].upper()
            decoded = unquote(f"%{octet}")
            decoded_chars.append(decoded if decoded in _UNRESERVED else f"%{octet}")
            index += 3
            continue
        decoded_chars.append(char)
        index += 1
    return quote("".join(decoded_chars), safe=safe + "%")


def _is_hex(pair: str) -> bool:
    """Return ``True`` when ``pair`` is a two-character hexadecimal string."""
    return len(pair) == 2 and all(char in "0123456789abcdefABCDEF" for char in pair)


def _apply_trailing_slash_policy(path: str, policy: str) -> str:
    """Apply the configured trailing-slash policy to a normalised path.

    ``canonical``
        Directory-style: extension-less paths gain a trailing slash, paths that
        name a document lose theirs.  This is the form most web servers already
        redirect to, so it minimises 301 churn.
    ``strip``
        Remove every trailing slash except on the root.
    ``preserve``
        Leave the path untouched.
    """
    if not path or policy == "preserve":
        return path
    if policy == "strip":
        return path if path == "/" else path.rstrip("/") or "/"
    stripped = path.rstrip("/") or "/"
    last = stripped.rsplit("/", 1)[-1]
    has_extension = "." in last and not last.startswith(".")
    if has_extension:
        return path.rstrip("/") or "/"
    return path if path.endswith("/") else f"{path}/"


def _filter_query(query: str, policy: NormalizeConfig) -> str:
    """Apply the query-parameter policy and emit a deterministic ordering."""
    if not query or policy.query_parameter_policy == "drop_all":
        return ""
    pairs = parse_qsl(query, keep_blank_values=True)
    if policy.query_parameter_policy == "explicit":
        drop = {name.lower() for name in policy.drop_query_params}
        allow = {name.lower() for name in policy.allowed_query_params}
        pairs = [
            (name, value)
            for name, value in pairs
            if name.lower() not in drop and (not allow or name.lower() in allow)
        ]
    pairs.sort(key=lambda item: (item[0], item[1]))
    return urlencode(pairs, doseq=False)


def page_id_for(canonical_uri: str) -> str:
    """Return the deterministic page identity for a canonical URI (INV-01)."""
    return stable_digest(canonical_uri, length=24)


def host_of(url: str) -> str:
    """Return the lower-cased host of ``url`` (empty for non-network schemes)."""
    return urlsplit(url).hostname or ""


# --------------------------------------------------------------------------- #
# Scope
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    """Outcome of a scope evaluation, always carrying a machine-readable reason."""

    accepted: bool
    reason: str

    def __bool__(self) -> bool:
        return self.accepted


@dataclass(slots=True)
class ScopePolicy:
    """Bounded acceptance predicate for the crawl frontier (plan section 5.4).

    ``accept(url, depth, count)`` is the conjunction of scheme, host, path,
    deny-rule, depth and page-count constraints.  Recursive traversal without
    this guard is operationally unsafe: "recursive" must never mean "crawl the
    internet" (invariant INV-14).
    """

    config: ScopeConfig
    seed_hosts: frozenset[str] = frozenset()
    _deny: tuple[object, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "_deny", tuple(compile_pattern(pattern) for pattern in self.config.deny_patterns)
        )

    @classmethod
    def from_seeds(cls, config: ScopeConfig, seeds: list[str]) -> ScopePolicy:
        """Build a policy whose implicit host allow-list is derived from seeds."""
        hosts = {host_of(seed) for seed in seeds if host_of(seed)}
        return cls(config=config, seed_hosts=frozenset(hosts))

    def accept(self, url: str, *, depth: int, accepted_count: int) -> ScopeDecision:
        """Evaluate the scope predicate for one canonical URL."""
        if not url:
            return ScopeDecision(False, "empty_url")
        parts = urlsplit(url)
        if parts.scheme not in self.config.allowed_schemes:
            return ScopeDecision(False, f"scheme_not_allowed:{parts.scheme}")
        if not self._host_allowed(parts.hostname or ""):
            return ScopeDecision(False, f"host_not_allowed:{parts.hostname or ''}")
        if self.config.allowed_paths and not any(
            parts.path.startswith(prefix) for prefix in self.config.allowed_paths
        ):
            return ScopeDecision(False, "path_not_allowed")
        for pattern in self._deny:
            if pattern.search(url):  # type: ignore[attr-defined]
                return ScopeDecision(False, f"deny_rule:{pattern.pattern}")  # type: ignore[attr-defined]
        if self.config.max_depth is not None and depth > self.config.max_depth:
            return ScopeDecision(False, f"max_depth_exceeded:{depth}")
        if accepted_count >= self.config.max_pages:
            return ScopeDecision(False, "max_pages_reached")
        return ScopeDecision(True, "accepted")

    def _host_allowed(self, host: str) -> bool:
        """Return whether ``host`` satisfies the host allow-list policy."""
        if not host:
            return True  # file:// and relative-only identities
        allowed = {item.lower() for item in self.config.allowed_hosts}
        if self.config.seed_hosts_are_allowed:
            allowed |= set(self.seed_hosts)
        if not allowed:
            return True
        if host in allowed:
            return True
        return bool(
            self.config.follow_subdomains and any(host.endswith(f".{item}") for item in allowed)
        )


@dataclass(frozen=True, slots=True)
class _RobotsRule:
    """One ``Allow``/``Disallow`` directive compiled for matching."""

    allow: bool
    pattern: str
    matcher: Any
    specificity: int


@dataclass(slots=True)
class RobotsRules:
    """RFC 9309 rule set for one host.

    Why this is not :class:`urllib.robotparser.RobotFileParser`
    ----------------------------------------------------------
    The standard-library parser predates RFC 9309 and does **not** implement the
    ``*`` and ``$`` path wildcards that the RFC defines and that large sites rely
    on.  Delegating to it means a directive such as ``Disallow: */cart/`` matches
    nothing at all, so the crawler reports "robots honoured" while quietly
    ignoring the rule.  Under-enforcing politeness silently is exactly the class
    of failure this project refuses to ship, so the matcher is implemented here:

    * ``*`` matches any sequence of characters, ``$`` anchors the end of the path;
    * the **most specific** (longest) matching pattern wins, per RFC 9309 2.2.2;
    * a tie between an ``Allow`` and a ``Disallow`` of equal length resolves to
      ``Allow``;
    * an empty ``Disallow:`` value grants access;
    * matching is performed against path **and** query, since directives such as
      ``Disallow: /*?sessionid=`` address the query string.
    """

    rules: tuple[_RobotsRule, ...] = ()
    sitemaps: tuple[str, ...] = ()
    crawl_delay: float = 0.0

    @classmethod
    def parse(cls, body: str, user_agent: str) -> RobotsRules:
        """Parse ``body``, keeping the group that best matches ``user_agent``."""
        token = _product_token(user_agent)
        groups: dict[str, list[tuple[bool, str]]] = {}
        sitemaps: list[str] = []
        delays: dict[str, float] = {}
        active: list[str] = []
        expecting_agent = True

        for raw_line in body.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            field_name, _, value = line.partition(":")
            field_name = field_name.strip().lower()
            value = value.strip()

            if field_name == "user-agent":
                if not expecting_agent:
                    active = []
                    expecting_agent = True
                agent = value.lower()
                active.append(agent)
                groups.setdefault(agent, [])
                continue
            if field_name == "sitemap":
                sitemaps.append(value)
                continue
            expecting_agent = False
            if field_name in {"allow", "disallow"} and active:
                for agent in active:
                    groups[agent].append((field_name == "allow", value))
            elif field_name == "crawl-delay" and active:
                try:
                    for agent in active:
                        delays[agent] = float(value)
                except ValueError:
                    continue

        selected = _select_group(groups, token)
        rules = tuple(
            _compile_rule(allow, pattern)
            for allow, pattern in groups.get(selected, [])
            if pattern or not allow  # an empty Disallow means "allow everything"
        )
        return cls(
            rules=tuple(rule for rule in rules if rule is not None),
            sitemaps=tuple(sitemaps),
            crawl_delay=delays.get(selected, 0.0),
        )

    def allowed(self, url: str) -> bool:
        """Return whether ``url`` may be fetched under these rules."""
        parts = urlsplit(url)
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"
        best: _RobotsRule | None = None
        for rule in self.rules:
            if not rule.matcher.match(target):
                continue
            if best is None or rule.specificity > best.specificity:
                best = rule
            elif rule.specificity == best.specificity and rule.allow:
                best = rule  # equal specificity: Allow wins (RFC 9309 2.2.2)
        return True if best is None else best.allow


@dataclass(slots=True)
class RobotsRegistry:
    """Per-host ``robots.txt`` rules, populated by the fetch layer.

    Politeness is an operational requirement for any crawler touching third-party
    hosts.  It is not part of the llms.txt proposal, and it is not optional
    engineering either: a host that publishes rules has stated its terms.
    """

    user_agent: str
    _rules: dict[str, RobotsRules | None] = field(default_factory=dict, repr=False)

    def install(self, host: str, body: str | None) -> None:
        """Register (or explicitly clear) the rules for ``host``.

        ``None`` records "no rules published" -- an absent or unreachable
        ``robots.txt`` grants access, which is the documented default.
        """
        self._rules[host] = None if body is None else RobotsRules.parse(body, self.user_agent)

    def knows(self, host: str) -> bool:
        """Return whether ``host`` has already been resolved."""
        return host in self._rules

    def allowed(self, url: str) -> bool:
        """Return whether ``url`` may be fetched; unknown hosts default to allowed."""
        rules = self._rules.get(host_of(url))
        return True if rules is None else rules.allowed(url)

    def sitemaps_for(self, host: str) -> tuple[str, ...]:
        """Return the sitemap URLs ``host`` advertises, if any."""
        rules = self._rules.get(host)
        return () if rules is None else rules.sitemaps

    def crawl_delay_for(self, host: str) -> float:
        """Return the host's requested crawl delay in seconds, or ``0.0``."""
        rules = self._rules.get(host)
        return 0.0 if rules is None else rules.crawl_delay


def _product_token(user_agent: str) -> str:
    """Return the RFC 9309 product token of our user-agent string."""
    return user_agent.split("/", 1)[0].strip().lower() or "*"


def _select_group(groups: dict[str, list[tuple[bool, str]]], token: str) -> str:
    """Return the most specific user-agent group applying to ``token``.

    RFC 9309 matches the product token case-insensitively and selects the most
    specific group; ``*`` is the fallback when no explicit group matches.
    """
    candidates = [agent for agent in groups if agent != "*" and agent in token]
    if candidates:
        return max(candidates, key=len)
    return "*" if "*" in groups else ""


def _compile_rule(allow: bool, pattern: str) -> _RobotsRule | None:
    """Compile one directive into an anchored regular expression."""
    if not pattern:
        return None
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    expression = "".join(".*" if char == "*" else re.escape(char) for char in body)
    try:
        matcher = re.compile(f"{expression}$" if anchored else expression)
    except re.error:  # pragma: no cover - defensive, patterns are simple
        return None
    return _RobotsRule(
        allow=allow, pattern=pattern, matcher=matcher, specificity=len(body.replace("*", ""))
    )


# --------------------------------------------------------------------------- #
# Output path mapping
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class OutputPathMapper:
    """Deterministic canonical-URI to ``docs/`` path mapping (plan section 16).

    Guarantees
    ----------
    * The same canonical URI always maps to the same path.
    * Two distinct canonical URIs never share a path; collisions (including
      case-insensitive collisions on Windows and macOS) are resolved with a
      deterministic digest suffix.
    * Every emitted component is filesystem-legal on Windows, macOS and Linux
      and is bounded in length.
    """

    output: OutputConfig
    #: Canonical-URI path prefix stripped before mapping.  Set for local-tree
    #: builds so that ``file:///C:/site/api/x.html`` mirrors to ``api/x/index.md``
    #: instead of embedding the builder's filesystem layout in the artifacts.
    path_prefix: str = ""
    _assigned: dict[str, str] = field(default_factory=dict, repr=False)
    _claimed: dict[str, str] = field(default_factory=dict, repr=False)

    def path_for(self, canonical_uri: str) -> str:
        """Return the ``docs``-relative POSIX path for ``canonical_uri``."""
        existing = self._assigned.get(canonical_uri)
        if existing is not None:
            return existing
        candidate = self._compose(canonical_uri)
        key = candidate.lower()
        owner = self._claimed.get(key)
        if owner is not None and owner != canonical_uri:
            stem, _, suffix = candidate.rpartition(".")
            candidate = f"{stem}__{short_digest(canonical_uri)}.{suffix}"
            key = candidate.lower()
        self._claimed[key] = canonical_uri
        self._assigned[canonical_uri] = candidate
        return candidate

    def assignments(self) -> dict[str, str]:
        """Return the canonical-URI to path map accumulated so far."""
        return dict(sorted(self._assigned.items()))

    def _compose(self, canonical_uri: str) -> str:
        """Build the unsuffixed candidate path for a canonical URI."""
        parts = urlsplit(canonical_uri)
        path = unquote(parts.path)
        if self.path_prefix and path.startswith(self.path_prefix):
            path = path[len(self.path_prefix) :]
        raw_segments = [segment for segment in path.split("/") if segment]
        segments = [self._sanitize(segment) for segment in raw_segments]
        query_suffix = f"__q_{short_digest(parts.query)}" if parts.query else ""

        if self.output.path_layout == "flat":
            if not segments:
                stem = "index"
            else:
                stem = segments[-1]
                segments = segments[:-1]
                stem = self._strip_document_extension(stem)
            filename = f"{stem}{query_suffix}.md"
            return str(PurePosixPath(*segments, filename)) if segments else filename

        if segments:
            last = self._strip_document_extension(segments[-1])
            # ``/a/index.html`` -- and, in a documentation repository, ``/a/README.md``
            # -- is the directory's own document, not a child of it.
            segments = (
                segments[:-1] if last.lower() in _DIRECTORY_INDEX_NAMES else [*segments[:-1], last]
            )
        filename = f"index{query_suffix}.md"
        return str(PurePosixPath(*segments, filename)) if segments else filename

    @staticmethod
    def _strip_document_extension(segment: str) -> str:
        """Remove a recognised document extension from a path segment."""
        stem, dot, extension = segment.rpartition(".")
        if dot and f".{extension.lower()}" in _DOCUMENT_EXTENSIONS and stem:
            return stem
        return segment

    def _sanitize(self, segment: str) -> str:
        """Return a filesystem-safe, length-bounded version of ``segment``."""
        cleaned = "".join(
            "-" if (char in _ILLEGAL_PATH_CHARS or ord(char) < 32) else char for char in segment
        )
        cleaned = unicodedata.normalize("NFC", cleaned).strip(" .")
        if not cleaned:
            cleaned = "_"
        if cleaned.lower() in _RESERVED_NAMES or cleaned.lower().split(".")[0] in _RESERVED_NAMES:
            cleaned = f"{cleaned}_"
        limit = self.output.max_path_component
        if len(cleaned) > limit:
            cleaned = f"{cleaned[: limit - 9]}-{short_digest(segment)}"
        return cleaned
