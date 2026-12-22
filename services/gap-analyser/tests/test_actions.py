"""Tests for action schema validation, ids, and run artifacts."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.actions import (  # noqa: E402
    load_actions,
    stable_action_id,
    validate_action_dict,
    validate_actions_file,
    write_run_artifacts,
)
from gap_analyser.models import Action, AnalysisResult, Evidence  # noqa: E402


def make_evidence(url: str = "https://relativclips.com/blog/clipping", **overrides):
    evidence = {
        "url": url,
        "title": "Clipping guide",
        "citation_count": 3,
        "quote": "Long videos produce the best clips.",
        "has": "a comparison table",
        "we_lack": "a side-by-side comparison",
        "status_code": 200,
        "domain": "relativclips.com",
    }
    evidence.update(overrides)
    return evidence


def make_action(**overrides):
    action = {
        "id": "act_0123456789ab",
        "prompt": "best ai clipping tool",
        "type": "new_page",
        "target_url": "https://relativclips.com/compare/opus-clip",
        "evidence": [make_evidence()],
        "diagnosis": "The answer cites a competitor page with the comparison we lack.",
        "draft": "# Draft\n\nOur page will compare the tools side by side.",
        "status": "draft",
    }
    action.update(overrides)
    return action


def make_result(settings) -> tuple[AnalysisResult, Action]:
    evidence = Evidence(
        url="https://relativclips.com/blog/clipping",
        title="Clipping guide",
        citation_count=3,
        quote="Long videos produce the best clips.",
        has="a comparison table",
        we_lack="a side-by-side comparison",
        status_code=200,
        domain="relativclips.com",
    )
    action = Action(
        id=stable_action_id("prompt-1", "new_page", "https://relativclips.com/compare"),
        rank=1,
        score=0.9,
        prompt_id="prompt-1",
        prompt="best ai clipping tool",
        type="new_page",
        target_url="https://relativclips.com/compare",
        evidence=[evidence],
        diagnosis="The answer cites a competitor page with the comparison we lack.",
        draft="# Draft\n\nCompare the tools side by side.",
        title="Comparison page",
    )
    result = AnalysisResult(
        run_id="run-test-1",
        generated_at="2026-12-23T00:00:00Z",
        window_start="2026-12-16",
        window_end="2026-12-23",
        brand_id=settings.brand_id,
        brand_name=settings.brand_name,
        actions=[action],
    )
    return result, action


def test_valid_action_passes():
    assert validate_action_dict(make_action()) == []


def test_valid_action_passes_when_evidence_url_was_crawled_with_trailing_slash():
    assert (
        validate_action_dict(
            make_action(),
            crawled_urls=["https://relativclips.com/blog/clipping/"],
        )
        == []
    )


def test_missing_evidence_is_rejected():
    action = make_action()
    del action["evidence"]
    errors = validate_action_dict(action)
    assert any("missing field: evidence" in error for error in errors)


def test_empty_evidence_list_is_rejected():
    errors = validate_action_dict(make_action(evidence=[]))
    assert "evidence must be a non-empty list" in errors


@pytest.mark.parametrize(
    "target_url",
    [
        "ftp://relativclips.com/compare",
        "relativclips.com/compare",
        "javascript:alert(1)",
        "https://exa mple.com/compare",
    ],
)
def test_non_http_target_is_rejected(target_url):
    errors = validate_action_dict(make_action(target_url=target_url))
    assert "target_url must be an http(s) URL" in errors


@pytest.mark.parametrize("status", ["published", "approved", "live"])
def test_non_draft_status_is_rejected(status):
    errors = validate_action_dict(make_action(status=status))
    assert any("invalid status" in error and "draft-only" in error for error in errors)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"draft": ""}, "draft must not be empty"),
        ({"draft": "   "}, "draft must not be empty"),
        ({"diagnosis": ""}, "diagnosis must not be empty"),
        ({"diagnosis": "  \n "}, "diagnosis must not be empty"),
    ],
)
def test_empty_draft_or_diagnosis_is_rejected(overrides, expected):
    errors = validate_action_dict(make_action(**overrides))
    assert expected in errors


def test_evidence_url_must_be_in_the_crawled_set():
    crawled = ["https://relativclips.com/blog/clipping"]

    not_crawled = make_action(
        evidence=[make_evidence(url="https://example.com/some-other-page")]
    )
    errors = validate_action_dict(not_crawled, crawled_urls=crawled)
    assert any("was not crawled" in error for error in errors)

    crawled_action = make_action(evidence=[make_evidence(url=crawled[0])])
    assert validate_action_dict(crawled_action, crawled_urls=crawled) == []


def test_stable_action_id_is_deterministic_and_depends_on_each_part():
    base = stable_action_id("prompt-1", "new_page", "https://relativclips.com/compare")
    assert base == stable_action_id(
        "prompt-1", "new_page", "https://relativclips.com/compare"
    )
    assert base.startswith("act_")
    assert len(base) == len("act_") + 12

    assert base != stable_action_id(
        "prompt-2", "new_page", "https://relativclips.com/compare"
    )
    assert base != stable_action_id(
        "prompt-1", "page_fix", "https://relativclips.com/compare"
    )
    assert base != stable_action_id(
        "prompt-1", "new_page", "https://relativclips.com/other"
    )


def test_write_run_artifacts_writes_run_files_and_latest_copy(settings):
    result, action = make_result(settings)
    out_dir = settings.output_dir / "artifacts"
    evidence_payload = {
        "evidence": [{"url": "https://relativclips.com/blog/clipping"}],
        "pages": 1,
    }

    paths = write_run_artifacts(
        out_dir,
        result,
        "# Report\n\nBody\n",
        evidence_payload=evidence_payload,
    )

    run_dir = out_dir / "runs" / result.run_id
    for key in ("actions", "report", "evidence", "run"):
        assert paths[key].is_file()
        assert paths[key].parent == run_dir

    payload = load_actions(paths["actions"])
    assert payload["schema_version"] == 1
    assert [item["id"] for item in payload["actions"]] == [action.id]

    assert paths["report"].read_text(encoding="utf-8") == "# Report\n\nBody\n"
    assert json.loads(paths["evidence"].read_text(encoding="utf-8")) == evidence_payload

    run_payload = json.loads(paths["run"].read_text(encoding="utf-8"))
    assert run_payload["run_id"] == result.run_id
    assert len(run_payload["actions"]) == 1

    latest = out_dir / "latest"
    assert latest.exists()
    assert paths["latest"] == latest
    assert (latest / "actions.json").is_file()
    assert (latest / "report.md").read_text(encoding="utf-8") == "# Report\n\nBody\n"
    assert (latest / "evidence.json").is_file()
    assert load_actions(latest / "actions.json")["actions"][0]["id"] == action.id

    latest_files = out_dir / "latest-files"
    for name in ("actions.json", "report.md", "evidence.json", "run.json"):
        assert (latest_files / name).is_file()


def test_load_actions_reads_object_and_array_shapes(tmp_path):
    action = make_action()

    object_path = tmp_path / "actions.json"
    object_path.write_text(
        json.dumps({"schema_version": 1, "actions": [action]}),
        encoding="utf-8",
    )
    object_payload = load_actions(object_path)
    assert object_payload["schema_version"] == 1
    assert object_payload["actions"] == [action]

    array_path = tmp_path / "actions-array.json"
    array_path.write_text(json.dumps([action]), encoding="utf-8")
    array_payload = load_actions(array_path)
    assert array_payload["schema_version"] == 1
    assert array_payload["actions"] == [action]

    missing = load_actions(tmp_path / "missing.json")
    assert missing["actions"] == []
    assert missing["missing"] is True

    unsupported = tmp_path / "unsupported.json"
    unsupported.write_text(json.dumps("nope"), encoding="utf-8")
    with pytest.raises(ValueError):
        load_actions(unsupported)


def test_validate_actions_file_catches_schema_errors(tmp_path):
    path = tmp_path / "actions.json"
    bad_action = make_action(status="published", target_url="not-a-url", draft="")
    path.write_text(json.dumps({"actions": [bad_action]}), encoding="utf-8")

    errors = validate_actions_file(path)

    assert errors
    assert all(error.startswith("actions[0]:") for error in errors)
    joined = " ".join(errors)
    assert "invalid status" in joined
    assert "target_url must be an http(s) URL" in joined
    assert "draft must not be empty" in joined

    path.write_text(json.dumps({"actions": ["not an object"]}), encoding="utf-8")
    assert validate_actions_file(path) == ["actions[0] is not an object"]

    path.write_text(json.dumps({"actions": [make_action()]}), encoding="utf-8")
    assert validate_actions_file(path) == []
