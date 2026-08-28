"""Incremental build manifest and failure-safe artifact publication.

Module role
-----------
Implements plan sections 19 and 22.  Two responsibilities:

1. **Manifest** -- the persistent ``canonical_uri -> {etag, last_modified,
   content_hash, structure_hash, output_path, outgoing_link_hash, build_version}``
   map that makes rebuilds incremental (invariant INV-12).  Without it every
   deploy is a full recrawl, which at 90K pages is hours of avoidable network.

2. **Atomic publication** -- write to a sibling temporary file, flush, fsync,
   then ``os.replace``.  ``os.replace`` is atomic on POSIX and on Windows
   (``MoveFileEx`` with ``MOVEFILE_REPLACE_EXISTING``), so a crashed or failing
   build can never leave a half-written document where the last known good
   artifact used to be (plan section 19).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .telemetry import get_logger

__all__ = ["ManifestEntry", "BuildManifest", "atomic_write_text", "atomic_write_bytes"]

_LOGGER = get_logger("manifest")

#: Incremented when the artifact format changes in a way that invalidates reuse.
MANIFEST_SCHEMA = "llmstxt-builder/manifest/1"


@dataclass(slots=True)
class ManifestEntry:
    """Recorded state of one page from the previous successful build."""

    canonical_uri: str
    page_id: str
    output_path: str
    content_hash: str = ""
    structure_hash: str = ""
    outgoing_link_hash: str = ""
    etag: str = ""
    last_modified: str = ""
    build_version: str = ""
    config_fingerprint: str = ""
    byte_length: int = 0
    fetched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic mapping."""
        return dict(sorted(asdict(self).items()))

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ManifestEntry:
        """Rebuild an entry, ignoring keys written by newer versions."""
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in payload.items() if key in known})


@dataclass(slots=True)
class BuildManifest:
    """Persistent, incremental build state keyed by canonical URI."""

    entries: dict[str, ManifestEntry] = field(default_factory=dict)
    build_version: str = ""
    config_fingerprint: str = ""

    # -- persistence ------------------------------------------------------- #

    @classmethod
    def load(cls, path: Path) -> BuildManifest:
        """Load a manifest, returning an empty one when absent or unreadable.

        A corrupt manifest is a recoverable condition: the build degrades to a
        full rebuild rather than failing, because the manifest is a cache, not a
        source of truth.
        """
        if not path.is_file():
            return cls()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _LOGGER.warning("manifest unreadable, forcing full rebuild: %s", exc)
            return cls()
        if payload.get("schema") != MANIFEST_SCHEMA:
            _LOGGER.warning("manifest schema mismatch, forcing full rebuild")
            return cls()
        entries = {
            item["canonical_uri"]: ManifestEntry.from_dict(item) for item in payload.get("entries", [])
        }
        return cls(
            entries=entries,
            build_version=payload.get("build_version", ""),
            config_fingerprint=payload.get("config_fingerprint", ""),
        )

    def save(self, path: Path) -> None:
        """Atomically write the manifest."""
        payload = {
            "schema": MANIFEST_SCHEMA,
            "build_version": self.build_version,
            "config_fingerprint": self.config_fingerprint,
            "entries": [entry.to_dict() for _, entry in sorted(self.entries.items())],
        }
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    # -- incremental decisions --------------------------------------------- #

    def get(self, canonical_uri: str) -> ManifestEntry | None:
        """Return the previous entry for ``canonical_uri``, if any."""
        return self.entries.get(canonical_uri)

    def usable(self, canonical_uri: str, config_fingerprint: str, build_version: str) -> ManifestEntry | None:
        """Return a previous entry only when it is still reusable.

        An entry is discarded when the configuration fingerprint or the builder
        version changed, because either can alter the output for unchanged
        input; reusing it would silently publish stale artifacts.
        """
        entry = self.entries.get(canonical_uri)
        if entry is None:
            return None
        if entry.config_fingerprint != config_fingerprint or entry.build_version != build_version:
            return None
        return entry

    def record(self, entry: ManifestEntry) -> None:
        """Insert or replace one entry."""
        self.entries[entry.canonical_uri] = entry

    def orphans(self, live_uris: set[str]) -> list[ManifestEntry]:
        """Return entries whose page is no longer reachable in this build."""
        return [entry for uri, entry in sorted(self.entries.items()) if uri not in live_uris]

    def prune(self, live_uris: set[str]) -> None:
        """Drop entries that are no longer reachable."""
        for entry in self.orphans(live_uris):
            self.entries.pop(entry.canonical_uri, None)


# --------------------------------------------------------------------------- #
# Atomic publication
# --------------------------------------------------------------------------- #


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` atomically.

    The temporary file is created in the destination directory so the final
    ``os.replace`` never crosses a filesystem boundary (a cross-device rename is
    not atomic and would degrade to copy-then-delete).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically with normalised newlines.

    Newlines are forced to ``\\n`` regardless of platform so that artifacts are
    byte-identical across Windows and POSIX builders -- a prerequisite for the
    determinism gate (invariant INV-11).
    """
    atomic_write_bytes(path, text.replace("\r\n", "\n").encode(encoding))
