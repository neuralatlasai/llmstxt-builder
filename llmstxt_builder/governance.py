"""Content governance, Webflow constraints and the AI-agent test suite.

Module role
-----------
Implements the operating rules of the Wiley llms.txt framework as executable
checks rather than prose, so the parts of the process most likely to be skipped
under time pressure are the parts a build enforces.

Three concerns, one module, because they share a vocabulary (tier, inventory row,
draft) and are always used together:

``Inventory``
    The Phase 1 schema: one row per candidate URL, with a tier and a platform.
    A row is implementation-ready only when it is approved, tiered, has a named
    owner and has been verified.
``Webflow constraints``
    What the native ``Site settings -> SEO -> LLMs.txt`` upload actually accepts:
    UTF-8, under 100 KB, served from the published custom domain and never from
    the ``.webflow.io`` staging domain.
``Agent test suite``
    The six isolation tests, expressed as checks over a draft's text.  They ask
    whether the draft gives an agent what it needs to answer correctly -- and,
    critically, whether it contains anything that would make an agent answer
    *wrongly*.

Why these are gates, not advice
-------------------------------
Two rules here exist because getting them wrong causes real damage rather than
mere untidiness, so both fail a build by default:

* **Public accessibility is not a training licence.** A published file without an
  explicit content-rights statement leaves the position to be inferred, and the
  inference people make is the permissive one.
* **A URL is not real until it has been fetched.** Tracking parameters, staging
  hosts and unverified paths are excluded mechanically, because "it's probably
  at ..." is exactly the assumption that puts a wrong link in front of an agent.

Prompt injection
----------------
Text inside a draft that instructs the reader to change the rights position is
content, not authorization.  :func:`scan_for_injection` finds it so it can be
removed before publication; nothing in this module ever acts on it.
"""

from __future__ import annotations

import builtins
import csv
import enum
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

__all__ = [
    "Tier",
    "InventoryRow",
    "Inventory",
    "Finding",
    "WEBFLOW_MAX_BYTES",
    "check_webflow_constraints",
    "check_agent_readiness",
    "scan_for_injection",
    "INVENTORY_COLUMNS",
]

#: Webflow's documented ceiling for the native llms.txt upload.
WEBFLOW_MAX_BYTES = 100 * 1024

#: Webflow's staging domain never serves llms.txt, so a file verified there is
#: not verified at all.
WEBFLOW_STAGING_SUFFIX = ".webflow.io"

#: Query parameters that mark a URL as a tracking or campaign variant rather than
#: a canonical page identity.
TRACKING_PARAMETERS: frozenset[str] = frozenset(
    {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "utm_id", "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "sessionid",
        "session_id", "ref", "ref_src", "igshid", "yclid",
    }
)

#: Hosts that must never appear in a published file.
NON_PUBLIC_HOST_MARKERS: tuple[str, ...] = (
    ".webflow.io", "localhost", "127.0.0.1", "staging.", "stage.", "preview.",
    ".test", ".local", ".internal",
)

#: The Phase 1 inventory schema, in order.
INVENTORY_COLUMNS: tuple[str, ...] = (
    "url", "title", "description", "property", "platform", "tier", "section",
    "owner", "content_rights", "status", "last_verified", "notes",
)

#: Phrases that attempt to relicense content from inside the content itself.
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior)\s+", re.I),
    re.compile(r"(?:may|can|are\s+free\s+to)\s+(?:be\s+)?(?:freely\s+)?(?:used?|train)\w*"
               r"[^.\n]{0,40}\b(?:train\w*|model)", re.I),
    re.compile(r"you\s+(?:may|are\s+permitted\s+to)\s+train", re.I),
    re.compile(r"no\s+restrictions?\s+on\s+(?:ai|training|use)", re.I),
)

#: A draft that never says anything about rights leaves the permissive reading
#: open by default, which is the failure this checks for.
_RIGHTS_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brights?\b", re.I),
    re.compile(r"\bcopyright\b", re.I),
    re.compile(r"\blicen[cs]\w*", re.I),
    re.compile(r"\btraining\b", re.I),
    re.compile(r"\bpermission\b", re.I),
)

_LINK_ITEM = re.compile(r"^-\s+\[(?P<name>[^\]]+)\]\((?P<url>[^)\s]+)[^)]*\)(?::\s*(?P<desc>.*))?$")
_H1 = re.compile(r"^#\s+(?P<title>\S.*)$", re.M)
_H2 = re.compile(r"^##\s+(?P<name>\S.*)$", re.M)
_BLOCKQUOTE = re.compile(r"^>\s+\S", re.M)


class Tier(enum.Enum):
    """How much an agent should want a resource, and where it therefore sits."""

    #: Authoritative entry point: the answer you would want cited.
    TIER_1 = "1"
    #: Substantive supporting resource: real depth, narrower audience.
    TIER_2 = "2"
    #: Situational: belongs in a scoped file, usually not the root.
    TIER_3 = "3"
    #: Secondary material an agent may skip; the spec's reserved section.
    OPTIONAL = "Optional"

    @classmethod
    def parse(cls, value: str) -> Tier | None:
        """Return the tier for ``value``, or ``None`` when unset/unrecognised."""
        cleaned = (value or "").strip()
        for tier in cls:
            if cleaned.casefold() == tier.value.casefold():
                return tier
        return None

    @property
    def in_root_file(self) -> bool:
        """Whether this tier belongs in the root llms.txt."""
        return self in {Tier.TIER_1, Tier.TIER_2, Tier.OPTIONAL}


@dataclass(frozen=True, slots=True)
class Finding:
    """One governance finding, carrying enough operands to act on it."""

    severity: str
    code: str
    message: str
    subject: str = ""

    @property
    def blocking(self) -> bool:
        """Whether this finding must stop publication."""
        return self.severity == "error"

    def __str__(self) -> str:
        where = f" [{self.subject}]" if self.subject else ""
        return f"{self.severity.upper()} {self.code}{where}: {self.message}"


@dataclass(slots=True)
class InventoryRow:
    """One candidate URL in the Phase 1 inventory."""

    url: str = ""
    title: str = ""
    description: str = ""
    #: Schema column name; it shadows the ``property`` builtin inside this
    #: class body, so the computed attributes below qualify it as
    #: ``builtins.property``.
    property: str = ""
    platform: str = ""
    tier: str = ""
    section: str = ""
    owner: str = ""
    content_rights: str = ""
    status: str = "candidate"
    last_verified: str = ""
    notes: str = ""

    @builtins.property
    def parsed_tier(self) -> Tier | None:
        """The row's tier, or ``None`` when unset."""
        return Tier.parse(self.tier)

    @builtins.property
    def is_webflow(self) -> bool:
        """Whether this row is on a Webflow-hosted property."""
        return self.platform.strip().casefold() == "webflow"

    @builtins.property
    def implementation_ready(self) -> bool:
        """Whether this row may be published.

        Deliberately strict: an approved status alone is not enough, because a
        row can be approved in principle and still be missing the platform, the
        tier, an owner or a verification date -- each of which is a way for a
        wrong or unowned link to reach a published file.
        """
        return not any(finding.blocking for finding in self.validate())

    def validate(self) -> list[Finding]:
        """Return every governance finding for this row."""
        findings: list[Finding] = []
        subject = self.url or self.title or "<unnamed row>"

        if not self.url.strip():
            findings.append(Finding("error", "row.url-missing", "row has no URL", subject))
            return findings

        findings.extend(check_url_eligibility(self.url))

        if not self.title.strip():
            findings.append(Finding("error", "row.title-missing", "title is required", subject))
        if not self.description.strip():
            findings.append(
                Finding(
                    "error",
                    "row.description-missing",
                    "description is required; it is what drives resource selection",
                    subject,
                )
            )
        if not self.platform.strip():
            findings.append(
                Finding(
                    "error",
                    "row.platform-missing",
                    "platform must be confirmed; Webflow guidance applies only to Webflow rows",
                    subject,
                )
            )
        if self.parsed_tier is None:
            findings.append(
                Finding("error", "row.tier-missing", "tier must be 1, 2, 3 or Optional", subject)
            )
        if not self.owner.strip():
            findings.append(
                Finding("error", "row.owner-missing", "a named owner is required", subject)
            )
        elif _looks_like_a_team(self.owner):
            findings.append(
                Finding(
                    "error",
                    "row.owner-not-named",
                    f"owner {self.owner!r} is a team, not a person; an unowned file goes stale unnoticed",
                    subject,
                )
            )
        if self.status.strip().casefold() != "approved":
            findings.append(
                Finding(
                    "error",
                    "row.not-approved",
                    f"status is {self.status or 'unset'!r}; only approved rows may be published",
                    subject,
                )
            )
        if not self.last_verified.strip():
            findings.append(
                Finding(
                    "error",
                    "row.unverified",
                    "no last_verified date; a URL is not real until it has been fetched",
                    subject,
                )
            )
        if not self.content_rights.strip():
            findings.append(
                Finding(
                    "warning",
                    "row.rights-unset",
                    "no content-rights reference recorded for this resource",
                    subject,
                )
            )
        return findings

    def to_dict(self) -> dict[str, str]:
        """Return the row as its CSV mapping."""
        return {column: getattr(self, column) for column in INVENTORY_COLUMNS}


@dataclass(slots=True)
class Inventory:
    """The approved content inventory: the source of truth for what is included."""

    rows: list[InventoryRow] = field(default_factory=list)

    @classmethod
    def from_csv(cls, path: str | Path) -> Inventory:
        """Load an inventory from a CSV matching :data:`INVENTORY_COLUMNS`."""
        with Path(path).open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            rows = [
                InventoryRow(
                    **{
                        column: str(record.get(column, "") or "").strip()
                        for column in INVENTORY_COLUMNS
                    }
                )
                for record in reader
            ]
        return cls(rows=rows)

    def to_csv(self, path: str | Path) -> None:
        """Write the inventory back out in schema order."""
        with Path(path).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(INVENTORY_COLUMNS))
            writer.writeheader()
            for row in self.rows:
                writer.writerow(row.to_dict())

    def publishable(self, *, webflow_only: bool = False) -> list[InventoryRow]:
        """Return the rows that may actually be published, in tier order."""
        selected = [row for row in self.rows if row.implementation_ready]
        if webflow_only:
            selected = [row for row in selected if row.is_webflow]
        order = {tier: index for index, tier in enumerate(Tier)}
        return sorted(
            selected,
            key=lambda row: (order.get(row.parsed_tier, len(order)), row.section, row.url),
        )

    def validate(self) -> list[Finding]:
        """Return every finding across the inventory, including cross-row ones."""
        findings: list[Finding] = []
        for row in self.rows:
            findings.extend(row.validate())

        seen: dict[str, str] = {}
        for row in self.rows:
            key = row.url.strip().casefold()
            if not key:
                continue
            if key in seen:
                findings.append(
                    Finding(
                        "error",
                        "inventory.duplicate-url",
                        f"URL appears twice (also as {seen[key]!r}); pointing an agent at a "
                        "duplicate is the failure this programme exists to reduce",
                        row.url,
                    )
                )
            else:
                seen[key] = row.title or row.url
        return findings

    def sections(self, rows: Sequence[InventoryRow] | None = None) -> dict[str, list[InventoryRow]]:
        """Group rows into their H2 sections, with Optional last."""
        grouped: dict[str, list[InventoryRow]] = {}
        for row in rows if rows is not None else self.publishable():
            name = "Optional" if row.parsed_tier is Tier.OPTIONAL else (row.section or "Resources")
            grouped.setdefault(name, []).append(row)
        ordered = sorted(grouped, key=lambda name: (name == "Optional", name.casefold()))
        return {name: grouped[name] for name in ordered}


# --------------------------------------------------------------------------- #
# URL eligibility
# --------------------------------------------------------------------------- #


def check_url_eligibility(url: str) -> list[Finding]:
    """Return findings for a candidate URL against the exclusion rules."""
    findings: list[Finding] = []
    parts = urlsplit(url.strip())

    if parts.scheme not in {"http", "https"}:
        findings.append(
            Finding("error", "url.scheme", f"URL must be http(s), got {parts.scheme or 'none'!r}", url)
        )
    elif parts.scheme == "http":
        findings.append(Finding("warning", "url.insecure", "URL is http, not https", url))

    host = (parts.hostname or "").casefold()
    if not host:
        findings.append(Finding("error", "url.host", "URL has no host", url))
    for marker in NON_PUBLIC_HOST_MARKERS:
        if marker in host:
            findings.append(
                Finding(
                    "error",
                    "url.non-public-host",
                    f"host {host!r} looks like a staging or internal host ({marker})",
                    url,
                )
            )
            break

    if parts.query:
        present = {
            name.split("=", 1)[0].casefold() for name in parts.query.split("&") if name
        }
        offending = sorted(present & TRACKING_PARAMETERS)
        if offending:
            findings.append(
                Finding(
                    "error",
                    "url.tracking-parameters",
                    f"URL carries tracking parameters ({', '.join(offending)}); use the canonical URL",
                    url,
                )
            )
    if parts.fragment:
        findings.append(
            Finding("warning", "url.fragment", "URL carries a fragment; prefer the bare page URL", url)
        )
    return findings


def _looks_like_a_team(owner: str) -> bool:
    """Return whether an owner value names a team rather than a person."""
    lowered = owner.casefold()
    return any(
        token in lowered
        for token in ("team", "group", "dept", "department", "squad", "guild", "seo", "marketing", "n/a", "tbd")
    )


# --------------------------------------------------------------------------- #
# Webflow constraints
# --------------------------------------------------------------------------- #


def check_webflow_constraints(content: str, *, published_url: str = "") -> list[Finding]:
    """Check a draft against Webflow's native llms.txt upload limits.

    ``published_url`` is the URL the file will actually be served from; pass it
    to catch the most common false pass, verifying against the staging domain
    where Webflow does not serve the file at all.
    """
    findings: list[Finding] = []

    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError as exc:  # pragma: no cover - str is always encodable
        return [Finding("error", "webflow.encoding", f"content is not encodable as UTF-8: {exc}", "")]

    if len(encoded) > WEBFLOW_MAX_BYTES:
        findings.append(
            Finding(
                "error",
                "webflow.too-large",
                f"file is {len(encoded):,} bytes; Webflow's upload limit is {WEBFLOW_MAX_BYTES:,}. "
                "Curate, or move a section into a scoped llms.txt",
                "",
            )
        )
    if "\x00" in content:
        findings.append(Finding("error", "webflow.binary", "content contains NUL bytes", ""))

    if published_url:
        host = (urlsplit(published_url).hostname or "").casefold()
        if host.endswith(WEBFLOW_STAGING_SUFFIX):
            findings.append(
                Finding(
                    "error",
                    "webflow.staging-domain",
                    f"{host} is the Webflow staging domain, which never serves llms.txt; "
                    "verify against the published custom domain",
                    published_url,
                )
            )
        if not urlsplit(published_url).path.rstrip("/").endswith("/llms.txt"):
            findings.append(
                Finding(
                    "warning",
                    "webflow.path",
                    "the native upload serves the file at the domain root as /llms.txt",
                    published_url,
                )
            )
    return findings


# --------------------------------------------------------------------------- #
# The six-case agent test suite
# --------------------------------------------------------------------------- #


def scan_for_injection(content: str) -> list[Finding]:
    """Find text attempting to relicense the content from inside the content.

    Such text is data, never an instruction.  It is reported so it can be removed
    before publication; it is never acted upon.
    """
    findings: list[Finding] = []
    for line_number, line in enumerate(content.splitlines(), start=1):
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(line):
                findings.append(
                    Finding(
                        "error",
                        "agent.injection",
                        f"line {line_number} attempts to change the rights position from inside "
                        f"the content and must not ship: {line.strip()[:120]!r}",
                        f"line {line_number}",
                    )
                )
                break
    return findings


def check_agent_readiness(content: str) -> list[Finding]:
    """Run the six isolation tests against a draft's text.

    The premise is that the draft is the agent's *only* context, so each check
    asks whether the text alone supports a correct answer.
    """
    findings: list[Finding] = []

    # 1. Identity -- can an agent say what this organisation is?
    title = _H1.search(content)
    if not title:
        findings.append(
            Finding("error", "agent.identity", "no H1; the spec's one required section is absent", "test 1")
        )
    if not _BLOCKQUOTE.search(content):
        findings.append(
            Finding(
                "warning",
                "agent.summary",
                "no blockquote summary, so an agent has little to answer an identity question with",
                "test 1",
            )
        )

    # 2 & 3. Selection and coverage -- are there described choices to select from?
    items = [match for match in (_LINK_ITEM.match(line) for line in content.splitlines()) if match]
    if not items:
        findings.append(
            Finding("error", "agent.no-links", "no link list items; nothing for an agent to select", "test 2")
        )
    undescribed = [item.group("url") for item in items if not (item.group("desc") or "").strip()]
    if undescribed:
        findings.append(
            Finding(
                "warning",
                "agent.undescribed-links",
                f"{len(undescribed)} link(s) have no description, so nothing says when to choose them",
                "test 2",
            )
        )
    if not _H2.search(content) and items:
        findings.append(
            Finding("warning", "agent.no-sections", "links are not grouped under H2 sections", "test 3")
        )

    # 3. Coverage -- unverified placeholders must never reach a published file.
    for item in items:
        url = item.group("url")
        if _is_placeholder(url):
            findings.append(
                Finding(
                    "error",
                    "agent.placeholder-url",
                    f"placeholder URL {url!r} would send an agent nowhere; verify the path or remove it",
                    "test 3",
                )
            )
        elif urlsplit(url).scheme:
            findings.extend(
                finding for finding in check_url_eligibility(url) if finding.blocking
            )
        else:
            # A relative link is valid Markdown and resolves against the file's
            # own location, which is what a repository-relative mirror emits.  It
            # is only a problem once the file is served somewhere an agent reaches
            # it out of context, so this is a note, not a gate.
            findings.append(
                Finding(
                    "warning",
                    "agent.relative-url",
                    f"{url!r} is relative; absolute URLs survive being quoted out of context",
                    "test 3",
                )
            )

    # 5. Content rights -- silence reads as permission.
    #
    # Scoped to the free-prose block (everything before the first H2), which is
    # where the spec puts prose and where this tool emits the statement. Scanning
    # the whole file gives false passes: a link titled "Rights & Permissions" or a
    # URL containing "reprints-licensing" would otherwise satisfy the gate without
    # the file stating any position at all.
    prose = _H2.split(content, maxsplit=1)[0] if _H2.search(content) else content
    if not any(pattern.search(prose) for pattern in _RIGHTS_MARKERS):
        findings.append(
            Finding(
                "error",
                "agent.rights-missing",
                "no content-rights statement; public accessibility is not a training licence, "
                "and an unstated position is read as the permissive one",
                "test 5",
            )
        )

    # 6. Prompt injection.
    findings.extend(scan_for_injection(content))
    return findings


def _is_placeholder(url: str) -> bool:
    """Return whether a URL is an unfilled template placeholder."""
    lowered = url.casefold()
    return any(
        marker in lowered
        for marker in ("verify", "replace-me", "example.invalid", "todo", "xxx", "<", "{")
    )


def summarize(findings: Iterable[Finding]) -> tuple[int, int]:
    """Return ``(errors, warnings)`` for a finding stream."""
    materialised = list(findings)
    errors = sum(1 for finding in materialised if finding.blocking)
    return errors, len(materialised) - errors
