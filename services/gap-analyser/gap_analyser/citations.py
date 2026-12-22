"""Citation URL normalization and parsing.

Elmo returns citations as `{url, domain, title, citationIndex}` per run and as
`{url, title, count}` in prompt snapshots. These helpers make both shapes safe
to deduplicate, filter, and use as evidence links.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import Citation

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "gclid",
    "dclid",
    "fbclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "ref_src",
    "ref_url",
}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)


def normalize_domain(value: str) -> str:
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlparse(value).netloc
    value = value.split("/", 1)[0].split(":", 1)[0]
    return value.removeprefix("www.").strip(".")


def domain_of(url: str) -> str:
    try:
        return normalize_domain(urlparse(url).netloc)
    except ValueError:
        return ""


def normalize_url(raw: str) -> str | None:
    """Return a canonical http(s) URL, or None when the value is not usable."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().strip("<>\"'`")
    value = value.rstrip(".,;:!?)]}")
    if not value:
        return None
    if value.startswith("//"):
        value = "https:" + value
    if not re.match(r"^[a-z][a-z0-9+.-]*:", value, re.IGNORECASE):
        if re.match(r"^[a-z0-9][a-z0-9.-]+\.[a-z]{2,}(?:[/:?#]|$)", value, re.IGNORECASE):
            value = "https://" + value
        else:
            return None

    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().strip(".")
    if not host or " " in host:
        return None
    host = host.removeprefix("www.")
    if host in LOCAL_HOSTS or host.endswith(".local"):
        return None
    if _is_private_host(host):
        return None

    try:
        port = parsed.port
    except ValueError:
        return None
    netloc = host
    if port and not ((parsed.scheme.lower() == "http" and port == 80) or (parsed.scheme.lower() == "https" and port == 443)):
        netloc = f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(query_pairs))

    return urlunparse((parsed.scheme.lower(), netloc, path or "/", "", query, ""))


def _is_private_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def citation_from_raw(raw: dict[str, Any], default_count: int = 1) -> Citation | None:
    url = normalize_url(str(raw.get("url") or ""))
    if not url:
        return None
    title = raw.get("title")
    title = str(title).strip() if title else None
    if title and len(title) > 256:
        title = title[:253] + "..."
    index_raw = raw.get("citationIndex", raw.get("citation_index", 0))
    try:
        index = int(index_raw or 0)
    except (TypeError, ValueError):
        index = 0
    try:
        count = int(raw.get("count", default_count) or default_count)
    except (TypeError, ValueError):
        count = default_count
    return Citation(
        url=url,
        domain=domain_of(url),
        title=title,
        citation_index=max(0, index),
        count=max(1, count),
    )


def parse_citations(items: Iterable[dict[str, Any] | Citation], default_count: int = 1) -> list[Citation]:
    """Normalize and deduplicate citations, summing counts and keeping the best title."""
    merged: dict[str, Citation] = {}
    for item in items:
        if isinstance(item, Citation):
            citation = item
            url = normalize_url(citation.url)
            if not url:
                continue
            citation = Citation(
                url=url,
                domain=domain_of(url),
                title=citation.title,
                citation_index=citation.citation_index,
                count=max(1, citation.count),
            )
        elif isinstance(item, dict):
            parsed = citation_from_raw(item, default_count=default_count)
            if not parsed:
                continue
            citation = parsed
        else:
            continue

        existing = merged.get(citation.url)
        if existing is None:
            merged[citation.url] = citation
            continue
        merged[citation.url] = Citation(
            url=existing.url,
            domain=existing.domain,
            title=existing.title or citation.title,
            citation_index=min(existing.citation_index, citation.citation_index),
            count=existing.count + citation.count,
        )
    return sorted(merged.values(), key=lambda c: (-c.count, c.citation_index, c.url))


def citations_from_snapshot(raw: dict[str, Any]) -> list[Citation]:
    citations = (raw.get("citations") or {}).get("citedUrlsTopK") or []
    return parse_citations([c for c in citations if isinstance(c, dict)])


def extract_urls_from_text(text: str) -> list[str]:
    """Fallback only: pull explicit URLs from an answer body."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for match in URL_IN_TEXT_RE.finditer(text):
        url = normalize_url(match.group(0))
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def is_public_http_url(url: str) -> bool:
    normalized = normalize_url(url)
    return bool(normalized)


def same_domain(url: str, domains: Iterable[str]) -> bool:
    host = domain_of(url)
    if not host:
        return False
    for raw in domains:
        domain = normalize_domain(raw)
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def top_citations(
    citations: Iterable[Citation],
    limit: int,
    exclude_domains: Iterable[str] = (),
) -> list[Citation]:
    excluded = [normalize_domain(d) for d in exclude_domains if normalize_domain(d)]
    result: list[Citation] = []
    for citation in parse_citations(citations):
        if any(
            citation.domain == domain or citation.domain.endswith("." + domain)
            for domain in excluded
        ):
            continue
        result.append(citation)
        if len(result) >= limit:
            break
    return result
