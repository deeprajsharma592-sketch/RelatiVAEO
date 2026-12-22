"""Whole-word brand and competitor mention detection.

Elmo's own judge is authoritative for its dashboard, but Phase 2 deliberately
re-checks mentions locally because the Phase 1 baseline used the development
stub judge. The rules here are intentionally conservative:

* names match as whole words, with an optional plural/possessive suffix;
* domains match only when they are complete domains (no `notrelativclips.com`);
* text inside URLs is masked before name matching, so a slug such as
  `/relativ-vs-opus` does not count as a brand mention;
* a bare domain or a link to a subject's domain does count, because AI answers
  often cite a company by URL instead of naming it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlparse

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
BARE_DOMAIN_RE = re.compile(
    r"(?<![\w@-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})(?![\w-]|\.[a-z0-9])",
    re.IGNORECASE,
)


def normalize_domain(value: str) -> str:
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlparse(value).netloc
    value = value.split("/", 1)[0].split(":", 1)[0]
    return value.removeprefix("www.").strip(".")


def domain_matches(host: str, subject_domains: Iterable[str]) -> bool:
    host = normalize_domain(host)
    for domain in subject_domains:
        domain = normalize_domain(domain)
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False


@dataclass(frozen=True)
class Subject:
    key: str
    name: str
    aliases: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    kind: str = "brand"

    @property
    def terms(self) -> tuple[str, ...]:
        values: list[str] = [self.name, *self.aliases]
        seen: set[str] = set()
        out: list[str] = []
        for value in values:
            value = re.sub(r"\s+", " ", value or "").strip()
            if not value or value.lower() in seen:
                continue
            seen.add(value.lower())
            out.append(value)
        return tuple(out)


@dataclass(frozen=True)
class MentionHit:
    subject: Subject
    term: str
    start: int
    end: int
    kind: str  # "name" or "domain"
    matched_text: str


def _name_pattern(term: str) -> re.Pattern[str]:
    # Allow an optional plural or possessive after a multi-character name.
    escaped = re.escape(term)
    return re.compile(rf"(?<![\w]){escaped}(?:['’]s|s)?(?![\w])", re.IGNORECASE | re.UNICODE)


def _domain_pattern(domain: str) -> re.Pattern[str]:
    escaped = re.escape(normalize_domain(domain))
    return re.compile(rf"(?<![\w-]){escaped}(?![\w.-])", re.IGNORECASE | re.UNICODE)


_NAME_CACHE: dict[str, re.Pattern[str]] = {}
_DOMAIN_CACHE: dict[str, re.Pattern[str]] = {}


def _compiled_name(term: str) -> re.Pattern[str]:
    if term not in _NAME_CACHE:
        _NAME_CACHE[term] = _name_pattern(term)
    return _NAME_CACHE[term]


def _compiled_domain(domain: str) -> re.Pattern[str]:
    key = normalize_domain(domain)
    if key not in _DOMAIN_CACHE:
        _DOMAIN_CACHE[key] = _domain_pattern(key)
    return _DOMAIN_CACHE[key]


def _mask_urls(text: str) -> str:
    """Replace URLs with spaces so names in slugs/paths do not count."""
    return URL_RE.sub(lambda m: " " * len(m.group(0)), text)


def _iter_url_domains(text: str) -> Iterable[tuple[str, int, int, str]]:
    for match in URL_RE.finditer(text):
        try:
            host = urlparse(match.group(0)).netloc
        except ValueError:
            continue
        if host:
            yield normalize_domain(host), match.start(), match.end(), match.group(0)


def detect_mentions(text: str, subjects: Iterable[Subject]) -> list[MentionHit]:
    """Return deduplicated mention hits, ordered by position."""
    if not text:
        return []
    subjects = list(subjects)
    hits: list[MentionHit] = []
    occupied: list[tuple[int, int]] = []

    # 1. URL/domain mentions (including bare domains).
    url_spans: list[tuple[int, int]] = []
    for match in URL_RE.finditer(text):
        url_spans.append((match.start(), match.end()))
        try:
            host = urlparse(match.group(0)).netloc
        except ValueError:
            continue
        for subject in subjects:
            if domain_matches(host, subject.domains):
                hits.append(
                    MentionHit(
                        subject=subject,
                        term=normalize_domain(host),
                        start=match.start(),
                        end=match.end(),
                        kind="domain",
                        matched_text=match.group(0),
                    )
                )
                occupied.append((match.start(), match.end()))

    for match in BARE_DOMAIN_RE.finditer(text):
        start, end = match.start(), match.end()
        if any(s <= start < e for s, e in url_spans):
            continue
        domain = normalize_domain(match.group(1))
        for subject in subjects:
            if domain_matches(domain, subject.domains):
                hits.append(
                    MentionHit(
                        subject=subject,
                        term=domain,
                        start=start,
                        end=end,
                        kind="domain",
                        matched_text=match.group(0),
                    )
                )
                occupied.append((start, end))

    # 2. Name mentions outside URLs and already-claimed domain spans.
    masked = _mask_urls(text)
    for subject in subjects:
        for term in subject.terms:
            for match in _compiled_name(term).finditer(masked):
                start, end = match.start(), match.end()
                if any(s <= start < e or s < end <= e for s, e in occupied):
                    continue
                hits.append(
                    MentionHit(
                        subject=subject,
                        term=term,
                        start=start,
                        end=end,
                        kind="name",
                        matched_text=text[start:end],
                    )
                )

    # Deduplicate overlapping hits from aliases: keep the longest match per
    # subject/span. Do not let a short alias claim the span before the longer
    # name is considered.
    hits.sort(key=lambda h: (h.start, -(h.end - h.start), h.subject.key))
    deduped: list[MentionHit] = []
    for hit in hits:
        if any(
            hit.subject.key == existing.subject.key
            and not (hit.end <= existing.start or hit.start >= existing.end)
            for existing in deduped
        ):
            continue
        deduped.append(hit)
    return sorted(deduped, key=lambda h: (h.start, h.subject.key))


def mentioned_subjects(text: str, subjects: Iterable[Subject]) -> list[Subject]:
    seen: set[str] = set()
    result: list[Subject] = []
    for hit in detect_mentions(text, subjects):
        if hit.subject.key not in seen:
            seen.add(hit.subject.key)
            result.append(hit.subject)
    return result


def is_mentioned(text: str, subject: Subject) -> bool:
    return bool(detect_mentions(text, [subject]))


def brand_subject(settings: object) -> Subject:
    return Subject(
        key="brand",
        name=getattr(settings, "brand_name"),
        aliases=tuple(getattr(settings, "brand_aliases", ())),
        domains=tuple(getattr(settings, "brand_domains", ())),
        kind="brand",
    )


def competitor_subjects(settings: object) -> list[Subject]:
    subjects: list[Subject] = []
    for raw in getattr(settings, "competitors", []) or []:
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        subjects.append(
            Subject(
                key=f"competitor:{name.lower()}",
                name=name,
                aliases=tuple(str(x) for x in (raw.get("aliases") or [])),
                domains=tuple(str(x) for x in (raw.get("domains") or [])),
                kind="competitor",
            )
        )
    return subjects


def all_subjects(settings: object) -> list[Subject]:
    return [brand_subject(settings), *competitor_subjects(settings)]
