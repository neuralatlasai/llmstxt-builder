"""Tests for canonicalization, scope enforcement and output-path mapping."""

from __future__ import annotations

import pytest

from llmstxt_builder.config import NormalizeConfig, OutputConfig, ScopeConfig
from llmstxt_builder.urlkit import (
    OutputPathMapper,
    RobotsRegistry,
    RobotsRules,
    ScopePolicy,
    canonicalize_url,
    page_id_for,
    resolve_url,
)

POLICY = NormalizeConfig()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://Example.COM:443/a/./b/../c", "https://example.com/a/c"),
        ("http://example.com:80/", "http://example.com/"),
        ("https://example.com/page.html#section", "https://example.com/page.html"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/%7Euser/", "https://example.com/~user/"),
        ("https://example.com/a%2fb", "https://example.com/a%2Fb"),
    ],
)
def test_canonicalization_rules(raw: str, expected: str) -> None:
    """Each documented normalisation step produces the canonical identity."""
    assert canonicalize_url(raw, POLICY) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "https://Example.com/A/B/../c?utm_source=x&id=4#frag",
        "http://example.com:80/dir",
        "https://example.com/%7Euser/page.html",
    ],
)
def test_canonicalization_is_idempotent(raw: str) -> None:
    """``f(f(u)) == f(u)`` -- required for safe re-canonicalization."""
    once = canonicalize_url(raw, POLICY)
    assert canonicalize_url(once, POLICY) == once


@pytest.mark.parametrize(
    ("policy", "raw", "expected"),
    [
        ("preserve", "https://e.example/dir", "https://e.example/dir"),
        ("preserve", "https://e.example/dir/", "https://e.example/dir/"),
        ("strip", "https://e.example/dir/", "https://e.example/dir"),
        ("canonical", "https://e.example/dir", "https://e.example/dir/"),
        ("canonical", "https://e.example/f.html/", "https://e.example/f.html"),
    ],
)
def test_trailing_slash_policies(policy: str, raw: str, expected: str) -> None:
    """Each trailing-slash policy behaves exactly as documented."""
    assert canonicalize_url(raw, NormalizeConfig(trailing_slash_policy=policy)) == expected


def test_query_policy_keeps_content_parameters_and_drops_tracking() -> None:
    """Tracking noise is removed; identity-bearing parameters survive."""
    url = "https://example.com/p?utm_source=news&id=7&page=2"
    assert canonicalize_url(url, POLICY) == "https://example.com/p?id=7&page=2"


def test_query_policy_drop_all_and_keep_all() -> None:
    """The two absolute policies behave as documented."""
    url = "https://example.com/p?b=2&a=1"
    assert canonicalize_url(url, NormalizeConfig(query_parameter_policy="drop_all")) == (
        "https://example.com/p"
    )
    assert canonicalize_url(url, NormalizeConfig(query_parameter_policy="keep_all")) == (
        "https://example.com/p?a=1&b=2"
    )


def test_resolve_url_rejects_non_navigational_schemes() -> None:
    """``javascript:``, ``mailto:`` and fragment-only links are not page targets."""
    base = "https://example.com/a/"
    assert resolve_url(base, "javascript:void(0)") == ""
    assert resolve_url(base, "mailto:x@example.com") == ""
    assert resolve_url(base, "#top") == ""
    assert resolve_url(base, "../b.html") == "https://example.com/b.html"


def test_page_id_is_deterministic_and_distinct() -> None:
    """Page identity is a pure function of the canonical URI (INV-01)."""
    assert page_id_for("https://a.example/") == page_id_for("https://a.example/")
    assert page_id_for("https://a.example/") != page_id_for("https://b.example/")


class TestScopePolicy:
    """The bounded acceptance predicate of plan section 5.4."""

    def _policy(self, **overrides: object) -> ScopePolicy:
        config = ScopeConfig(**overrides)  # type: ignore[arg-type]
        return ScopePolicy.from_seeds(config, ["https://example.com/"])

    def test_accepts_seed_host(self) -> None:
        decision = self._policy().accept("https://example.com/x", depth=0, accepted_count=0)
        assert decision.accepted

    def test_rejects_foreign_host_with_reason(self) -> None:
        decision = self._policy().accept("https://other.example/x", depth=0, accepted_count=0)
        assert not decision.accepted
        assert decision.reason.startswith("host_not_allowed")

    def test_enforces_depth_and_page_bounds(self) -> None:
        policy = self._policy(max_depth=1, max_pages=2)
        assert not policy.accept("https://example.com/x", depth=2, accepted_count=0).accepted
        assert not policy.accept("https://example.com/x", depth=0, accepted_count=2).accepted

    def test_deny_patterns_take_precedence(self) -> None:
        policy = self._policy(deny_patterns=(r"\.pdf$",))
        assert not policy.accept("https://example.com/a.pdf", depth=0, accepted_count=0).accepted

    def test_subdomains_only_when_enabled(self) -> None:
        assert not self._policy().accept(
            "https://docs.example.com/x", depth=0, accepted_count=0
        ).accepted
        allowed = ScopePolicy.from_seeds(
            ScopeConfig(follow_subdomains=True, allowed_hosts=("example.com",)), []
        )
        assert allowed.accept("https://docs.example.com/x", depth=0, accepted_count=0).accepted


class TestOutputPathMapper:
    """Deterministic ``docs/`` mapping (plan section 16)."""

    def _mapper(self, **overrides: object) -> OutputPathMapper:
        return OutputPathMapper(OutputConfig(**overrides))  # type: ignore[arg-type]

    def test_directory_layout(self) -> None:
        mapper = self._mapper()
        assert mapper.path_for("https://e.example/products/ai/model/") == "products/ai/model/index.md"
        assert mapper.path_for("https://e.example/api/reference.html") == "api/reference/index.md"
        assert mapper.path_for("https://e.example/") == "index.md"

    def test_flat_layout(self) -> None:
        mapper = self._mapper(path_layout="flat")
        assert mapper.path_for("https://e.example/api/reference.html") == "api/reference.md"

    def test_query_variants_do_not_collide(self) -> None:
        mapper = self._mapper()
        first = mapper.path_for("https://e.example/p?lang=en")
        second = mapper.path_for("https://e.example/p?lang=fr")
        assert first != second
        assert first.startswith("p/index__q_")

    def test_case_insensitive_collisions_are_disambiguated(self) -> None:
        mapper = self._mapper()
        first = mapper.path_for("https://e.example/Docs/")
        second = mapper.path_for("https://e.example/docs/")
        assert first.lower() != second.lower()

    def test_mapping_is_stable_across_calls(self) -> None:
        mapper = self._mapper()
        assert mapper.path_for("https://e.example/a/") == mapper.path_for("https://e.example/a/")

    def test_components_are_filesystem_safe_and_bounded(self) -> None:
        mapper = self._mapper(max_path_component=24)
        path = mapper.path_for("https://e.example/" + "x" * 80 + "/")
        component = path.split("/")[0]
        assert len(component) <= 24
        assert not set(component) & set('<>:"\\|?*')

    def test_windows_reserved_names_are_escaped(self) -> None:
        assert self._mapper().path_for("https://e.example/con/").startswith("con_")

    def test_path_prefix_is_stripped(self) -> None:
        mapper = OutputPathMapper(OutputConfig(), path_prefix="/C:/build/site/")
        assert mapper.path_for("file:///C:/build/site/api/x.html") == "api/x/index.md"


class TestRobotsRules:
    """RFC 9309 conformance.

    The standard-library parser implements neither ``*`` nor ``$``, so a rule
    like ``Disallow: */cart/`` would match nothing and the crawler would report
    "robots honoured" while ignoring it.  These cases pin the real semantics.
    """

    WILDCARD_BODY = (
        "User-agent: *\n"
        "Disallow: */cart/\n"
        "Disallow: /*?sessionid=\n"
        "Disallow: /private/\n"
        "Allow: /private/public/\n"
        "Disallow: /*.pdf$\n"
        "Sitemap: https://e.example/sitemap.xml\n"
    )

    def _rules(self, *lines: str, agent: str = "llmstxt-builder/1.0") -> RobotsRules:
        """Parse a rule set, defaulting to the wildcard corpus above."""
        return RobotsRules.parse("\n".join(lines) if lines else self.WILDCARD_BODY, agent)

    @pytest.mark.parametrize(
        ("url", "allowed"),
        [
            ("https://e.example/", True),
            ("https://e.example/en-us/cart/", False),          # leading wildcard
            ("https://e.example/shop/cart/item", False),       # wildcard mid-path
            ("https://e.example/search?sessionid=9", False),   # wildcard before query
            ("https://e.example/search?q=book", True),
            ("https://e.example/private/", False),
            ("https://e.example/private/public/x", True),      # longer Allow wins
            ("https://e.example/manual.pdf", False),           # end anchor matches
            ("https://e.example/manual.pdf.html", True),       # end anchor does not
        ],
    )
    def test_wildcard_and_anchor_semantics(self, url: str, allowed: bool) -> None:
        assert self._rules().allowed(url) is allowed

    def test_most_specific_rule_wins_regardless_of_order(self) -> None:
        rules = self._rules("User-agent: *", "Allow: /a/b/c/", "Disallow: /a/")
        assert rules.allowed("https://e.example/a/b/c/page")
        assert not rules.allowed("https://e.example/a/other")

    def test_equal_specificity_resolves_to_allow(self) -> None:
        rules = self._rules("User-agent: *", "Disallow: /x/", "Allow: /x/")
        assert rules.allowed("https://e.example/x/page")

    def test_empty_disallow_grants_access(self) -> None:
        rules = self._rules("User-agent: *", "Disallow:")
        assert rules.allowed("https://e.example/anything")

    def test_a_specific_group_overrides_the_wildcard_group(self) -> None:
        rules = self._rules(
            "User-agent: *", "Disallow: /", "", "User-agent: llmstxt-builder", "Disallow: /admin/"
        )
        assert rules.allowed("https://e.example/public")
        assert not rules.allowed("https://e.example/admin/x")

    def test_unrelated_specific_group_is_not_applied(self) -> None:
        rules = self._rules(
            "User-agent: *", "Disallow: /a/", "", "User-agent: googlebot", "Disallow: /"
        )
        assert rules.allowed("https://e.example/b/")
        assert not rules.allowed("https://e.example/a/")

    def test_grouped_user_agents_share_rules(self) -> None:
        rules = self._rules("User-agent: alpha", "User-agent: llmstxt-builder", "Disallow: /no/")
        assert not rules.allowed("https://e.example/no/x")

    def test_comments_and_blank_lines_are_ignored(self) -> None:
        rules = self._rules("# comment", "User-agent: *  # all", "", "Disallow: /x/ # no")
        assert not rules.allowed("https://e.example/x/y")

    def test_sitemaps_and_crawl_delay_are_exposed(self) -> None:
        rules = self._rules(
            "Sitemap: https://e.example/s.xml", "User-agent: *", "Crawl-delay: 2.5", "Disallow: /x/"
        )
        assert rules.sitemaps == ("https://e.example/s.xml",)
        assert rules.crawl_delay == 2.5

    def test_empty_document_allows_everything(self) -> None:
        assert RobotsRules.parse("", "agent/1").allowed("https://e.example/x")


def test_robots_registry_defaults_to_allow_for_unknown_hosts() -> None:
    """An unreachable or absent robots.txt must not silently block a crawl."""
    registry = RobotsRegistry(user_agent="test-agent")
    assert registry.allowed("https://unknown.example/x")
    registry.install("blocked.example", "User-agent: *\nDisallow: /private")
    assert not registry.allowed("https://blocked.example/private/x")
    assert registry.allowed("https://blocked.example/public")
