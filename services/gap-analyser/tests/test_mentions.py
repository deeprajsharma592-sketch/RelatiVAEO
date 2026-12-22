"""Tests for whole-word brand and competitor mention detection."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.mentions import (  # noqa: E402
    all_subjects,
    brand_subject,
    detect_mentions,
    is_mentioned,
    mentioned_subjects,
)


@pytest.fixture()
def subjects(settings):
    return all_subjects(settings)


def _keys(subjects_: list) -> list[str]:
    return [subject.key for subject in subjects_]


@pytest.mark.parametrize(
    "text",
    [
        "RelatiV is our pick for short-form clips.",
        "RelatiV Clips turns long videos into shorts.",
        "RelatiV AI is the newer name for the product.",
        "Read more at relativclips.com.",
        "Read more at www.relativclips.com today.",
        "Plans live at https://www.relativclips.com/pricing.",
        "Plans live at https://relativclips.com/pricing?ref=nav.",
    ],
)
def test_brand_mentions_count(settings, subjects, text):
    found = mentioned_subjects(text, subjects)
    assert "brand" in _keys(found)
    assert is_mentioned(text, brand_subject(settings))


@pytest.mark.parametrize(
    "text",
    [
        "This is a relative comparison, not a product.",
        "The theory of relativity is unrelated.",
        "notrelativclips.com belongs to someone else.",
        "relativclips.com.evil.com is a phishing lookalike.",
        "Visit https://relativclips.com.evil.com/plans instead.",
    ],
)
def test_lookalikes_do_not_count(subjects, text):
    assert detect_mentions(text, subjects) == []
    assert mentioned_subjects(text, subjects) == []


@pytest.mark.parametrize(
    ("text", "expected_key"),
    [
        ("Opus Clip is a strong competitor.", "competitor:opus clip"),
        ("I have been testing OpusClip this week.", "competitor:opus clip"),
        ("Opus.pro offers a free tier.", "competitor:opus clip"),
        ("OPUS CLIP is everywhere in search results.", "competitor:opus clip"),
        ("opusclip keeps showing up in answers.", "competitor:opus clip"),
        ("Vizard has auto-captions.", "competitor:vizard"),
        ("Vizard.ai has auto-captions.", "competitor:vizard"),
        ("VIZARD.AI keeps ranking.", "competitor:vizard"),
        ("Klap is quick.", "competitor:klap"),
        ("Klap.app is quick.", "competitor:klap"),
        ("KLAP.APP keeps ranking.", "competitor:klap"),
    ],
)
def test_competitor_mentions_count(subjects, text, expected_key):
    assert _keys(mentioned_subjects(text, subjects)) == [expected_key]


def test_url_slug_is_not_a_name_mention_but_the_domain_is(subjects):
    slug_only = "Compare the two tools: https://example.com/relativ-vs-opusclip"
    assert detect_mentions(slug_only, subjects) == []

    brand_url = "Read the comparison at https://relativclips.com/blog/relativ-vs-opusclip"
    hits = detect_mentions(brand_url, subjects)
    assert len(hits) == 1
    assert hits[0].subject.key == "brand"
    assert hits[0].kind == "domain"


def test_bare_domain_in_parentheses_counts(subjects):
    hits = detect_mentions("Our site (relativclips.com) has the details.", subjects)
    assert [(hit.subject.key, hit.kind) for hit in hits] == [("brand", "domain")]


@pytest.mark.parametrize("text", ["RelatiV Clips", "RelatiV AI", "RelatiV's clips"])
def test_overlapping_aliases_deduplicate_to_one_hit(subjects, text):
    hits = detect_mentions(text, subjects)
    assert len(hits) == 1
    assert hits[0].subject.key == "brand"


def test_mentioned_subjects_returns_unique_subjects(subjects):
    text = "RelatiV Clips is compared with Opus Clip, OpusClip and relativclips.com."
    found = mentioned_subjects(text, subjects)
    keys = _keys(found)
    assert keys == ["brand", "competitor:opus clip"]
    assert len(keys) == len(set(keys))
