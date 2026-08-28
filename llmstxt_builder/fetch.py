"""Multi-tier resource acquisition: local files, pooled HTTP, browser fallback.

Module role
-----------
Implements plan section 6.  Acquisition is *progressive*, never browser-first:

``Tier A`` local/static file read -- no network stack is touched at all;
``Tier B`` pooled asynchronous HTTP with conditional requests, HTTP/2 where the
          transport supports it, bounded global and per-host concurrency,
          deterministic backoff and politeness delays;
``Tier C`` headless-browser rendering, entered only when Tier B produced an
          insufficient DOM (SPA shell, client-rendered content) or when the
          configuration demands it.

Why not render everything
-------------------------
A browser costs roughly two to three orders of magnitude more CPU and memory per
page than an HTTP GET plus parse.  Rendering 90,000 pages by default is the
single most effective way to make this pipeline fail its throughput target
(plan section 21), so Tier C is a fallback with a measured hit rate
(``pages_rendered_browser``), not a default.

Dependency posture
------------------
:mod:`httpx` and :mod:`playwright` are optional.  When httpx is absent the
transport degrades to :mod:`urllib.request` executed on the default thread pool:
slower, but the package still runs.  When Playwright is absent, Tier C reports a
typed diagnostic instead of raising.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from .config import BuilderConfig, FetchConfig
from .dom import decode_html
from .errors import TransportUnavailableError
from .hashing import stable_digest
from .markdown_source import is_markdown_path
from .telemetry import MetricsRegistry, get_logger
from .urlkit import RobotsRegistry, host_of

__all__ = ["FetchResult", "Fetcher", "LocalSource", "iso_now"]

_LOGGER = get_logger("fetch")

#: HTTP status codes worth retrying: transient server and rate-limit conditions.
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

#: Status codes by which a host explicitly asks the client to slow down.  These
#: throttle the whole origin, not just the request that received them.
_BACKPRESSURE_STATUS = frozenset({429, 503})

#: Grace period allowing the headless-browser driver's subprocess transport to
#: close through the event loop rather than at interpreter shutdown.
_DRIVER_SHUTDOWN_GRACE_SECONDS = 0.25

#: Content types accepted as HTML documents.
_HTML_TYPES = ("text/html", "application/xhtml+xml", "application/xml", "text/xml")


def iso_now() -> str:
    """Return the current UTC timestamp in ISO-8601 form (a volatile field)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(slots=True)
class FetchResult:
    """Outcome of one acquisition attempt."""

    url: str
    final_url: str = ""
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    text: str = ""
    encoding: str = ""
    tier: str = ""
    from_cache: bool = False
    not_modified: bool = False
    elapsed_ms: float = 0.0
    error: str = ""

    @property
    def ok(self) -> bool:
        """Return whether the result carries usable content."""
        return not self.error and (self.not_modified or bool(self.body) or bool(self.text))

    @property
    def content_type(self) -> str:
        """Return the bare media type, lower-cased."""
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    @property
    def is_html(self) -> bool:
        """Return whether the payload should be handed to the HTML parser."""
        media = self.content_type
        return not media or any(media.startswith(item) for item in _HTML_TYPES)

    @property
    def is_markdown(self) -> bool:
        """Return whether the payload is a Markdown source document."""
        return self.content_type in {"text/markdown", "text/x-markdown"}

    @property
    def etag(self) -> str:
        """Return the response ETag, if any."""
        return self.headers.get("etag", "")

    @property
    def last_modified(self) -> str:
        """Return the response Last-Modified value, if any."""
        return self.headers.get("last-modified", "")


# --------------------------------------------------------------------------- #
# Transports
# --------------------------------------------------------------------------- #


class _Transport(Protocol):
    """Minimal async HTTP transport contract."""

    async def get(self, url: str, headers: Mapping[str, str], timeout: float) -> FetchResult:
        """Perform one GET and return a populated :class:`FetchResult`."""

    async def aclose(self) -> None:
        """Release transport resources."""


class _HttpxTransport:
    """Pooled HTTP/2-capable transport backed by :mod:`httpx`."""

    def __init__(self, config: FetchConfig) -> None:
        import httpx  # noqa: PLC0415 - optional dependency, imported on demand

        limits = httpx.Limits(
            max_connections=config.concurrency,
            max_keepalive_connections=config.concurrency,
        )
        self._httpx = httpx
        try:
            self._client = httpx.AsyncClient(
                http2=config.http2,
                follow_redirects=True,
                limits=limits,
                verify=config.verify_tls,
                timeout=httpx.Timeout(config.timeout_seconds),
                headers={"user-agent": config.user_agent},
            )
        except ImportError:  # http2 extra missing
            self._client = httpx.AsyncClient(
                http2=False,
                follow_redirects=True,
                limits=limits,
                verify=config.verify_tls,
                timeout=httpx.Timeout(config.timeout_seconds),
                headers={"user-agent": config.user_agent},
            )

    async def get(self, url: str, headers: Mapping[str, str], timeout: float) -> FetchResult:
        """Perform one GET with the shared connection pool."""
        started = time.perf_counter()
        try:
            response = await self._client.get(url, headers=dict(headers), timeout=timeout)
        except Exception as exc:  # httpx raises a wide family of transport errors
            return FetchResult(
                url=url,
                tier="http",
                error=f"{type(exc).__name__}: {exc}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
        return FetchResult(
            url=url,
            final_url=str(response.url),
            status=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=response.content,
            tier="http",
            not_modified=response.status_code == 304,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    async def aclose(self) -> None:
        """Close the underlying client."""
        await self._client.aclose()


class _UrllibTransport:
    """Fallback transport using :mod:`urllib.request` on the default executor.

    Correct but connection-pool-free; used only when :mod:`httpx` is missing.
    """

    def __init__(self, config: FetchConfig) -> None:
        self._config = config

    async def get(self, url: str, headers: Mapping[str, str], timeout: float) -> FetchResult:
        """Perform one blocking GET off the event loop."""
        return await asyncio.to_thread(self._blocking_get, url, dict(headers), timeout)

    def _blocking_get(self, url: str, headers: dict[str, str], timeout: float) -> FetchResult:
        import urllib.error  # noqa: PLC0415
        import urllib.request  # noqa: PLC0415

        started = time.perf_counter()
        request = urllib.request.Request(url, headers={"user-agent": self._config.user_agent, **headers})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                body = response.read(self._config.max_response_bytes)
                return FetchResult(
                    url=url,
                    final_url=response.geturl(),
                    status=response.status,
                    headers={key.lower(): value for key, value in response.headers.items()},
                    body=body,
                    tier="http",
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                )
        except urllib.error.HTTPError as exc:
            return FetchResult(
                url=url,
                status=exc.code,
                headers={key.lower(): value for key, value in (exc.headers or {}).items()},
                tier="http",
                not_modified=exc.code == 304,
                error="" if exc.code == 304 else f"HTTPError {exc.code}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
        except Exception as exc:
            return FetchResult(
                url=url,
                tier="http",
                error=f"{type(exc).__name__}: {exc}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

    async def aclose(self) -> None:
        """No pooled resources to release."""


# --------------------------------------------------------------------------- #
# Response cache
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _ResponseCache:
    """Content-addressed on-disk cache of raw responses.

    Enables two things the manifest alone cannot: replaying a 304 into real
    bytes, and rebuilding offline after a successful crawl.
    """

    directory: Path

    def _paths(self, url: str) -> tuple[Path, Path]:
        digest = stable_digest(url, length=32)
        bucket = self.directory / digest[:2]
        return bucket / f"{digest}.body", bucket / f"{digest}.json"

    def load(self, url: str) -> FetchResult | None:
        """Return the cached response for ``url``, or ``None``."""
        body_path, meta_path = self._paths(url)
        if not (body_path.is_file() and meta_path.is_file()):
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            body = body_path.read_bytes()
        except (OSError, json.JSONDecodeError):
            return None
        return FetchResult(
            url=url,
            final_url=meta.get("final_url", url),
            status=int(meta.get("status", 200)),
            headers=dict(meta.get("headers", {})),
            body=body,
            tier=meta.get("tier", "http"),
            from_cache=True,
        )

    def store(self, result: FetchResult) -> None:
        """Persist a successful response."""
        if not result.body:
            return
        body_path, meta_path = self._paths(result.url)
        body_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            body_path.write_bytes(result.body)
            meta_path.write_text(
                json.dumps(
                    {
                        "final_url": result.final_url,
                        "status": result.status,
                        "headers": result.headers,
                        "tier": result.tier,
                        "stored_at": iso_now(),
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
        except OSError as exc:  # pragma: no cover - disk pressure
            _LOGGER.warning("cache write failed for %s: %s", result.url, exc)


# --------------------------------------------------------------------------- #
# Fetcher
# --------------------------------------------------------------------------- #


class Fetcher:
    """Bounded, polite, multi-tier acquisition front end.

    Concurrency model (plan section 20): one global semaphore caps total
    in-flight requests, a per-host semaphore caps per-origin pressure, and a
    per-host monotonic clock enforces the politeness delay.  Task creation is
    driven by the pipeline's frontier, never one unbounded task per URL.
    """

    def __init__(self, config: BuilderConfig, metrics: MetricsRegistry) -> None:
        self._config = config
        self._fetch = config.fetch
        self._metrics = metrics
        self._transport: _Transport | None = None
        self._browser: Any = None
        self._playwright: Any = None
        self._global_semaphore = asyncio.Semaphore(config.fetch.concurrency)
        self._browser_semaphore = asyncio.Semaphore(config.fetch.browser_concurrency)
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._host_next_slot: dict[str, float] = {}
        #: Per-host spacing accrued from throttling responses (seconds).
        self._host_penalty: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._cache = _ResponseCache(Path(config.fetch.cache_dir)) if config.fetch.cache_dir else None
        self.robots = RobotsRegistry(user_agent=config.fetch.user_agent)
        #: Public-URL to local-path map used when a site tree is mirrored under
        #: its production origin.  Pages then carry their real identities while
        #: still being read from disk -- no network, no staging deployment.
        self.local_map: dict[str, Path] = {}

    # -- lifecycle --------------------------------------------------------- #

    async def __aenter__(self) -> Fetcher:
        self._transport = _make_transport(self._fetch)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._transport is not None:
            await self._transport.aclose()
            self._transport = None
        await self._close_browser()

    # -- public API -------------------------------------------------------- #

    async def fetch(self, url: str, *, etag: str = "", last_modified: str = "") -> FetchResult:
        """Acquire ``url`` through the cheapest sufficient tier.

        Conditional headers are sent when the manifest supplied validators; a
        ``304`` short-circuits to the cached body, which is the mechanism that
        makes large-site rebuilds cheap (plan section 6.3).
        """
        mapped = self.local_map.get(url)
        if mapped is not None:
            return self._read_local(url, path=mapped, last_modified=last_modified)
        if url.startswith("file://") or not urlsplit(url).scheme:
            return self._read_local(url, last_modified=last_modified)

        headers: dict[str, str] = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        if self._fetch.conditional_requests:
            if etag:
                headers["if-none-match"] = etag
            if last_modified:
                headers["if-modified-since"] = last_modified

        result = await self._http_with_retries(url, headers)

        if result.not_modified and self._cache is not None:
            cached = self._cache.load(url)
            if cached is not None:
                cached.not_modified = True
                cached.from_cache = True
                cached.elapsed_ms = result.elapsed_ms
                result = cached
        elif result.ok and result.body and self._cache is not None:
            self._cache.store(result)

        if result.body:
            result.text, result.encoding = decode_html(
                result.body, declared_charset=_charset_of(result.headers)
            )
            self._metrics.increment("bytes_downloaded", len(result.body))

        if self._should_render(result):
            rendered = await self._render(url, validators=result)
            if rendered is not None:
                return rendered
        return result

    async def load_robots(self, url: str) -> None:
        """Fetch and install ``robots.txt`` for the host of ``url`` (once)."""
        host = host_of(url)
        if not host or self.robots.knows(host):
            return
        parts = urlsplit(url)
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        result = await self._http_with_retries(robots_url, {"accept": "text/plain"}, retries=1)
        if result.ok and result.status == 200 and result.body:
            body, _ = decode_html(result.body)
            self.robots.install(host, body)
        else:
            self.robots.install(host, None)

    # -- HTTP with retries ------------------------------------------------- #

    async def _http_with_retries(
        self, url: str, headers: dict[str, str], *, retries: int | None = None
    ) -> FetchResult:
        """Execute a GET with bounded, deterministic exponential backoff.

        Backoff is deterministic (no jitter) because reproducible runs are worth
        more here than thundering-herd smoothing: concurrency is already bounded
        per host, which is the real herd control.
        """
        if self._transport is None:  # pragma: no cover - defensive
            raise TransportUnavailableError("fetcher used outside its async context")
        attempts = self._fetch.max_retries if retries is None else retries
        host = host_of(url)
        result = FetchResult(url=url, tier="http", error="not attempted")
        for attempt in range(attempts + 1):
            async with self._global_semaphore, self._host_semaphore(host):
                await self._respect_politeness(host)
                result = await self._transport.get(url, headers, self._fetch.timeout_seconds)
            if result.status in _BACKPRESSURE_STATUS:
                self._apply_backpressure(host, result)
            if result.not_modified or (result.ok and result.status < 400):
                return result
            if result.status not in _RETRYABLE_STATUS and not result.error:
                return result
            if attempt >= attempts:
                break
            delay = min(
                self._fetch.backoff_max_seconds, self._fetch.backoff_base_seconds * (2**attempt)
            )
            delay = max(delay, _retry_after(result.headers))
            _LOGGER.debug("retrying %s in %.2fs (attempt %d)", url, delay, attempt + 1)
            await asyncio.sleep(delay)
        if not result.error and result.status >= 400:
            result.error = f"HTTP {result.status}"
        return result

    def _host_semaphore(self, host: str) -> asyncio.Semaphore:
        """Return (creating on first use) the per-host concurrency gate."""
        semaphore = self._host_semaphores.get(host)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._fetch.per_host_concurrency)
            self._host_semaphores[host] = semaphore
        return semaphore

    def _effective_delay(self, host: str) -> float:
        """Return the spacing this host is currently owed.

        The largest of three claims wins: the configured delay, the
        ``Crawl-delay`` the host published in ``robots.txt``, and any penalty
        this crawler has accrued by being throttled.  A host's own stated rate is
        never quietly overridden by a faster local setting.
        """
        return max(
            self._fetch.request_delay_seconds,
            self.robots.crawl_delay_for(host),
            self._host_penalty.get(host, 0.0),
        )

    async def _respect_politeness(self, host: str) -> None:
        """Sleep until this host's next permitted request slot.

        The slot is always honoured, even when the configured delay is zero:
        backpressure pushes the slot forward, and ignoring it would defeat the
        cooldown the host asked for.
        """
        delay = self._effective_delay(host)
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            earliest = self._host_next_slot.get(host, 0.0)
            if earliest > now:
                await asyncio.sleep(earliest - now)
            if delay > 0:
                self._host_next_slot[host] = max(now, earliest) + delay

    def _apply_backpressure(self, host: str, result: FetchResult) -> None:
        """Slow the whole host down after it signals overload (429/503).

        Per-request retry backoff is not enough: the host is rate-limiting the
        *crawler*, not one URL, so every in-flight and future request to that
        origin must wait.  ``Retry-After`` is honoured when present, and the
        per-host penalty doubles on each signal up to the configured ceiling, so
        a crawl that is too fast converges on a rate the host tolerates instead
        of failing repeatedly at the original rate.
        """
        requested = _retry_after(result.headers)
        penalty = min(
            self._fetch.backoff_max_seconds,
            max(self._host_penalty.get(host, 0.0) * 2.0, self._fetch.backoff_base_seconds),
        )
        self._host_penalty[host] = penalty
        wait = max(requested, penalty)
        now = time.monotonic()
        self._host_next_slot[host] = max(self._host_next_slot.get(host, 0.0), now) + wait
        self._metrics.increment("backpressure_events")
        _LOGGER.warning(
            "%s returned HTTP %d; pausing that host for %.1fs and spacing to %.1fs",
            host,
            result.status,
            wait,
            penalty,
        )

    # -- local tier -------------------------------------------------------- #

    def _read_local(self, url: str, *, path: Path | None = None, last_modified: str = "") -> FetchResult:
        """Tier A: read a local file with no network stack involvement.

        The modification timestamp plays the role ``Last-Modified`` plays over
        HTTP, so a local static-site rebuild is incremental for exactly the same
        reason a crawl is (invariant INV-12).
        """
        started = time.perf_counter()
        path = path if path is not None else _path_from_url(url)
        try:
            stat = path.stat()
        except OSError as exc:
            return FetchResult(url=url, tier="local", error=f"{type(exc).__name__}: {exc}")
        stamp = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
        if last_modified and last_modified == stamp:
            return FetchResult(
                url=url,
                final_url=url,
                status=304,
                headers={"last-modified": stamp},
                tier="local",
                not_modified=True,
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
        try:
            body = path.read_bytes()
        except OSError as exc:
            return FetchResult(url=url, tier="local", error=f"{type(exc).__name__}: {exc}")
        text, encoding = decode_html(body)
        return FetchResult(
            url=url,
            final_url=url,
            status=200,
            headers={"content-type": _media_type_for(path), "last-modified": stamp},
            body=body,
            text=text,
            encoding=encoding,
            tier="local",
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    # -- browser tier ------------------------------------------------------ #

    def _should_render(self, result: FetchResult) -> bool:
        """Decide whether Tier C is warranted (plan section 6.2)."""
        mode = self._fetch.browser_fallback
        if mode == "never":
            return False
        if result.not_modified:
            # The page is unchanged and its artifact will be reused; paying for a
            # browser render here would be pure waste on every rebuild.
            return False
        if mode == "always":
            return True
        if not result.is_html or result.error:
            return False
        return _meaningful_text_length(result.text) < self._fetch.sufficiency_min_text_chars

    async def _render(self, url: str, *, validators: FetchResult | None = None) -> FetchResult | None:
        """Tier C: render with a headless browser, if one is available.

        The originating response's cache validators are carried over: a rendered
        page whose HTML never changes must still be reusable on the next build,
        and the browser step does not produce validators of its own.
        """
        started = time.perf_counter()
        try:
            page_html = await self._render_with_playwright(url)
        except TransportUnavailableError as exc:
            _LOGGER.debug("browser fallback unavailable for %s: %s", url, exc)
            return None
        except Exception as exc:  # pragma: no cover - browser runtime failure
            _LOGGER.warning("browser render failed for %s: %s", url, exc)
            return None
        if page_html is None:
            return None
        self._metrics.increment("pages_rendered_browser")
        body = page_html.encode("utf-8")
        headers = {"content-type": "text/html; charset=utf-8"}
        if validators is not None:
            for name in ("etag", "last-modified"):
                if validators.headers.get(name):
                    headers[name] = validators.headers[name]
        return FetchResult(
            url=url,
            final_url=url,
            status=200,
            headers=headers,
            body=body,
            text=page_html,
            encoding="utf-8",
            tier="browser",
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    async def _render_with_playwright(self, url: str) -> str | None:
        """Return the rendered DOM for ``url`` using a shared browser instance."""
        async with self._browser_semaphore:
            if self._browser is None:
                try:
                    from playwright.async_api import async_playwright  # noqa: PLC0415
                except ImportError as exc:
                    raise TransportUnavailableError("playwright is not installed") from exc
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True)
            context = await self._browser.new_context(user_agent=self._fetch.user_agent)
            try:
                page = await context.new_page()
                await page.goto(
                    url,
                    wait_until=self._fetch.browser_wait_until,
                    timeout=self._fetch.browser_timeout_seconds * 1000,
                )
                return str(await page.content())
            finally:
                await context.close()

    async def _close_browser(self) -> None:
        """Shut down the browser and its driver, if started."""
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
            # Playwright's driver runs as a subprocess.  Yielding to the loop lets
            # its transport close through the normal path; without this the
            # Windows proactor reaps it at interpreter shutdown and prints a
            # ResourceWarning traceback that looks like a build failure but is not.
            await asyncio.sleep(_DRIVER_SHUTDOWN_GRACE_SECONDS)


# --------------------------------------------------------------------------- #
# Local site source
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class LocalSource:
    """Enumerates a local static-site tree as crawlable pseudo-URLs (Tier A)."""

    root: Path
    include_globs: tuple[str, ...]
    base_url: str = ""
    exclude_dirs: tuple[str, ...] = ()

    def urls(self) -> list[str]:
        """Return every matching document as a URL, in deterministic order.

        Directory aliases are excluded: they exist so that links written as
        ``/docs/`` resolve, not so the same document is published twice.
        """
        return [self._to_url(path) for path in self._files()]

    def mapping(self) -> dict[str, Path]:
        """Return ``{url: local_path}`` for every matching document.

        Directory-style aliases (``/docs/`` for ``/docs/index.html``) are added
        so that links written in either form resolve to the same page identity.
        """
        result: dict[str, Path] = {}
        for path in self._files():
            url = self._to_url(path)
            result[url] = path
            if path.stem == "index" and self.base_url:
                result.setdefault(url.rsplit("/", 1)[0] + "/", path)
        return result

    def _files(self) -> list[Path]:
        """Return every included file, in deterministic order.

        Excluded directories are filtered here rather than by glob patterns
        because a repository's ``.git`` directory alone can hold more files than
        its entire published content.
        """
        excluded = set(self.exclude_dirs)
        found: set[Path] = set()
        for pattern in self.include_globs:
            for path in self.root.glob(pattern):
                if path.is_file() and not excluded & set(path.relative_to(self.root).parts):
                    found.add(path)
        return sorted(found)

    def _to_url(self, path: Path) -> str:
        """Map a local path to its URL identity."""
        if self.base_url:
            relative = path.relative_to(self.root).as_posix()
            base = self.base_url if self.base_url.endswith("/") else f"{self.base_url}/"
            return f"{base}{relative}"
        return path.resolve().as_uri()

    def __iter__(self) -> Iterator[str]:
        return iter(self.urls())


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _make_transport(config: FetchConfig) -> _Transport:
    """Return the best available transport for this interpreter."""
    try:
        return _HttpxTransport(config)
    except ImportError:
        _LOGGER.info("httpx unavailable; falling back to urllib transport")
        return _UrllibTransport(config)


def _charset_of(headers: Mapping[str, str]) -> str:
    """Extract the charset parameter from a Content-Type header."""
    content_type = headers.get("content-type", "")
    for part in content_type.split(";")[1:]:
        name, _, value = part.strip().partition("=")
        if name.strip().lower() == "charset":
            return value.strip().strip("\"'")
    return ""


def _retry_after(headers: Mapping[str, str]) -> float:
    """Return the ``Retry-After`` delay in seconds, or ``0.0``."""
    value = headers.get("retry-after", "").strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        return 0.0


def _meaningful_text_length(html_text: str) -> int:
    """Approximate the visible text length without building a DOM.

    A cheap heuristic on purpose: it runs on every fetched page, so it must cost
    far less than the parse it may trigger.  Script and style bodies are removed
    because an SPA shell is mostly script.
    """
    if not html_text:
        return 0
    lowered = html_text.lower()
    visible: list[str] = []
    index = 0
    length = len(html_text)
    while index < length:
        char = html_text[index]
        if char != "<":
            visible.append(char)
            index += 1
            continue
        tag_end = lowered.find(">", index)
        if tag_end < 0:
            break
        name = lowered[index + 1 : tag_end].strip().lstrip("/").split(" ")[0]
        if name in {"script", "style", "template"}:
            closing = lowered.find(f"</{name}>", tag_end)
            index = length if closing < 0 else closing + len(name) + 3
            continue
        index = tag_end + 1
    return len(" ".join("".join(visible).split()))


def _media_type_for(path: Path) -> str:
    """Return the media type implied by a local file's extension."""
    return "text/markdown" if is_markdown_path(path.name) else "text/html"


def _path_from_url(url: str) -> Path:
    """Convert a ``file://`` URL (or bare path) to a filesystem path."""
    if not url.startswith("file://"):
        return Path(url)
    from urllib.request import url2pathname  # noqa: PLC0415

    parts = urlsplit(url)
    return Path(url2pathname(parts.path))
