"""Tests for citation URL normalization, parsing, and filtering."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.citations import (  # noqa: E402
    domain_of,
    is_public_http_url,
    normalize_url,
    parse_citations,
    same_domain,
    top_citations,
)
from gap_analyser.models import Citation  # noqa: E402


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com/a#section", "https://example.com/a"),
        (
            "https://example.com/a?utm_source=news&utm_medium=email"
            "&utm_campaign=spring&gclid=1&fbclid=2&id=7#top",
            "https://example.com/a?id=7",
        ),
        ("https://example.com/blog/", "https://example.com/blog"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/a//b//c/", "https://example.com/a/b/c"),
        ("https://example.com:443/x", "https://example.com/x"),
        ("http://example.com:80/x", "http://example.com/x"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
        ("https://www.example.com/x", "https://example.com/x"),
        ("HTTPS://WWW.Example.COM/A", "https://example.com/A"),
        ("http://example.com/a?b=2&a=1", "http://example.com/a?a=1&b=2"),
        ("example.com/page", "https://example.com/page"),
        ("relativclips.com", "https://relativclips.com/"),
        ("example.com/page?utm_source=one", "https://example.com/page"),
        ("//example.com/x", "https://example.com/x"),
    ],
)
def test_normalize_url_canonicalizes(raw, expected):
    assert normalize_url(raw) == expected
    assert is_public_http_url(raw) is True


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        "mailto:hello@example.com",
        "ftp://example.com/file",
        "http://localhost/x",
        "http://localhost:8080/x",
        "http://127.0.0.1/x",
        "http://0.0.0.0/x",
        "http://[::1]/x",
        "http://10.0.0.5/x",
        "http://172.16.5.4/x",
        "http://192.168.1.10/x",
        "http://",
        "https://",
        "https://exa mple.com/x",
        "not a url",
        "example",
        "",
        None,
    ],
)
def test_normalize_url_rejects_unusable_values(raw):
    assert normalize_url(raw) is None
    assert is_public_http_url(raw) is False


def test_domain_of_strips_www_and_port():
    assert domain_of("https://www.Example.com:8443/x") == "example.com"


def test_parse_citations_dedupes_canonical_urls_and_sums_counts():
    items = [
        {
            "url": "https://www.example.com/a/?utm_source=newsletter",
            "count": 2,
            "citationIndex": 3,
        },
        {
            "url": "https://example.com/a#section",
            "title": "Canonical title",
            "count": 1,
            "citationIndex": 5,
        },
        {
            "url": "https://example.com/a?utm_campaign=spring",
            "count": 1,
            "citationIndex": 2,
        },
        {"url": "javascript:alert(1)", "count": 9},
        {"url": "not a url", "count": 4},
    ]

    citations = parse_citations(items)

    assert len(citations) == 1
    citation = citations[0]
    assert citation.url == "https://example.com/a"
    assert citation.domain == "example.com"
    assert citation.title == "Canonical title"
    assert citation.citation_index == 2
    assert citation.count == 4


def test_parse_citations_accepts_objects_and_uses_default_count():
    merged = parse_citations(
        [
            Citation(
                url="https://example.com/b?utm_medium=email",
                domain="example.com",
                title="B",
                citation_index=4,
                count=2,
            )
        ]
    )
    assert [c.url for c in merged] == ["https://example.com/b"]
    assert merged[0].count == 2

    defaulted = parse_citations([{"url": "https://example.com/c"}], default_count=4)
    assert defaulted[0].count == 4


def test_top_citations_excludes_brand_domains_and_respects_limit(settings):
    citations = [
        {"url": "https://relativclips.com/blog/a", "count": 100},
        {"url": "https://www.relativclips.com/blog/b", "count": 90},
        {"url": "https://blog.relativclips.com/post", "count": 80},
        {"url": "https://first.example.com/a", "count": 3},
        {"url": "https://second.example.com/b", "count": 2},
        {"url": "https://third.example.com/c", "count": 1},
    ]

    top = top_citations(citations, 2, exclude_domains=settings.brand_domains)
    assert [c.domain for c in top] == ["first.example.com", "second.example.com"]

    assert len(top_citations(citations, 1, exclude_domains=settings.brand_domains)) == 1
    assert len(top_citations(citations, 10, exclude_domains=settings.brand_domains)) == 3

    unfiltered = top_citations(citations, 10)
    assert len(unfiltered) == 6
    assert unfiltered[0].domain == "relativclips.com"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://blog.relativclips.com/post", True),
        ("https://www.relativclips.com/post", True),
        ("https://relativclips.com/post", True),
        ("https://relativclips.com.evil.com/post", False),
        ("https://notrelativclips.com/post", False),
        ("https://example.com/post", False),
        ("not a url", False),
    ],
)
def test_same_domain_handles_subdomains(settings, url, expected):
    assert same_domain(url, settings.brand_domains) == expected
