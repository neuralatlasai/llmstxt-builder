"""Tests for acquisition politeness, backpressure and tier selection.

A crawler that ignores a host's stated limits is not "fast", it is broken.  These
tests pin the mechanisms that keep the fetch layer a good citizen.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from llmstxt_builder.config import BuilderConfig
from llmstxt_builder.fetch import Fetcher, FetchResult
from llmstxt_builder.telemetry import MetricsRegistry


def make_fetcher(**fetch_overrides: object) -> Fetcher:
    """Build a fetcher with a throwaway configuration."""
    config = BuilderConfig.from_mapping(
        {
            "input": {"mode": "urls", "seeds": ["https://e.example/"]},
            "fetch": {"cache_dir": "", **fetch_overrides},  # type: ignore[dict-item]
        }
    ).validate()
    return Fetcher(config, MetricsRegistry())


class TestPolitenessSpacing:
    """Per-host spacing is the floor, and the host's own claim wins."""

    def test_configured_delay_is_used(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=0.75)
        assert fetcher._effective_delay("e.example") == pytest.approx(0.75)

    def test_published_crawl_delay_overrides_a_faster_local_setting(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=0.1)
        fetcher.robots.install("e.example", "User-agent: *\nCrawl-delay: 5\nDisallow: /x/\n")
        assert fetcher._effective_delay("e.example") == pytest.approx(5.0)

    def test_a_faster_published_delay_does_not_speed_us_up(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=2.0)
        fetcher.robots.install("e.example", "User-agent: *\nCrawl-delay: 0.1\n")
        assert fetcher._effective_delay("e.example") == pytest.approx(2.0)

    async def test_spacing_is_actually_awaited(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=0.05)
        started = time.monotonic()
        await fetcher._respect_politeness("e.example")
        await fetcher._respect_politeness("e.example")
        # Windows' timer granularity is coarse; assert the wait happened at all.
        assert time.monotonic() - started >= 0.03

    async def test_distinct_hosts_do_not_block_each_other(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=0.2)
        await fetcher._respect_politeness("a.example")
        started = time.monotonic()
        await fetcher._respect_politeness("b.example")
        assert time.monotonic() - started < 0.2


class TestBackpressure:
    """429/503 throttles the origin, not just the one request."""

    def _throttled(self, status: int = 429, **headers: str) -> FetchResult:
        return FetchResult(url="https://e.example/x", status=status, headers=dict(headers))

    def test_penalty_is_applied_to_the_whole_host(self) -> None:
        fetcher = make_fetcher(request_delay_seconds=0.0, backoff_base_seconds=0.5)
        assert fetcher._effective_delay("e.example") == 0.0
        fetcher._apply_backpressure("e.example", self._throttled())
        assert fetcher._effective_delay("e.example") >= 0.5

    def test_penalty_doubles_on_repeated_signals(self) -> None:
        fetcher = make_fetcher(backoff_base_seconds=0.5, backoff_max_seconds=8.0)
        fetcher._apply_backpressure("e.example", self._throttled())
        first = fetcher._effective_delay("e.example")
        fetcher._apply_backpressure("e.example", self._throttled())
        assert fetcher._effective_delay("e.example") > first

    def test_penalty_is_capped(self) -> None:
        fetcher = make_fetcher(backoff_base_seconds=1.0, backoff_max_seconds=4.0)
        for _ in range(10):
            fetcher._apply_backpressure("e.example", self._throttled())
        assert fetcher._effective_delay("e.example") <= 4.0

    def test_retry_after_is_honoured(self) -> None:
        fetcher = make_fetcher(backoff_base_seconds=0.1)
        before = time.monotonic()
        fetcher._apply_backpressure("e.example", self._throttled(**{"retry-after": "3"}))
        assert fetcher._host_next_slot["e.example"] >= before + 3.0

    def test_service_unavailable_also_applies_backpressure(self) -> None:
        fetcher = make_fetcher(backoff_base_seconds=0.5)
        fetcher._apply_backpressure("e.example", self._throttled(status=503))
        assert fetcher._effective_delay("e.example") >= 0.5

    def test_backpressure_is_counted(self) -> None:
        metrics = MetricsRegistry()
        config = BuilderConfig.from_mapping(
            {"input": {"mode": "urls", "seeds": ["https://e.example/"]}, "fetch": {"cache_dir": ""}}
        )
        fetcher = Fetcher(config, metrics)
        fetcher._apply_backpressure("e.example", self._throttled())
        assert metrics.value("backpressure_events") == 1

    async def test_a_cooldown_is_awaited_even_with_no_configured_delay(self) -> None:
        """A zero configured delay must not bypass a cooldown the host asked for."""
        fetcher = make_fetcher(request_delay_seconds=0.0)
        fetcher._host_next_slot["e.example"] = time.monotonic() + 0.05
        started = time.monotonic()
        await fetcher._respect_politeness("e.example")
        assert time.monotonic() - started >= 0.04


class TestSufficiencyTest:
    """Tier C is entered on evidence, not on assumption."""

    def _result(self, html: str, **kwargs: object) -> FetchResult:
        return FetchResult(
            url="https://e.example/",
            status=200,
            headers={"content-type": "text/html"},
            text=html,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_a_content_rich_page_does_not_trigger_rendering(self) -> None:
        fetcher = make_fetcher(browser_fallback="auto", sufficiency_min_text_chars=200)
        assert not fetcher._should_render(self._result(f"<p>{'word ' * 200}</p>"))

    def test_a_script_only_shell_triggers_rendering(self) -> None:
        fetcher = make_fetcher(browser_fallback="auto", sufficiency_min_text_chars=200)
        shell = "<html><body><div id='root'></div><script>" + ("x=1;" * 500) + "</script></body></html>"
        assert fetcher._should_render(self._result(shell))

    def test_never_mode_disables_rendering(self) -> None:
        fetcher = make_fetcher(browser_fallback="never")
        assert not fetcher._should_render(self._result("<html></html>"))

    def test_always_mode_forces_rendering(self) -> None:
        fetcher = make_fetcher(browser_fallback="always")
        assert fetcher._should_render(self._result(f"<p>{'word ' * 500}</p>"))

    def test_an_unchanged_page_is_never_re_rendered(self) -> None:
        """A 304 means reuse; paying for a browser on every rebuild is waste."""
        fetcher = make_fetcher(browser_fallback="always")
        assert not fetcher._should_render(self._result("", not_modified=True))

    def test_non_html_is_not_rendered(self) -> None:
        fetcher = make_fetcher(browser_fallback="auto")
        result = FetchResult(
            url="https://e.example/a.json",
            status=200,
            headers={"content-type": "application/json"},
            text="{}",
        )
        assert not fetcher._should_render(result)


def test_fetcher_requires_its_async_context() -> None:
    """Using the fetcher without entering it is a typed error, not an AttributeError."""
    from llmstxt_builder.errors import TransportUnavailableError

    fetcher = make_fetcher()
    with pytest.raises(TransportUnavailableError):
        asyncio.run(fetcher._http_with_retries("https://e.example/", {}))
