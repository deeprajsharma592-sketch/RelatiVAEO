"""Action schema, validation, and atomic artifact writing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Iterable

from .models import ACTION_TYPES, Action, AnalysisResult, Evidence


class ActionValidationError(ValueError):
    pass


def stable_action_id(prompt_id: str, action_type: str, target_url: str) -> str:
    digest = hashlib.sha1(f"{prompt_id}|{action_type}|{target_url}".encode("utf-8")).hexdigest()
    return f"act_{digest[:12]}"


def _is_http_url(value: str) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://")) and " " not in value


def validate_action_dict(
    action: dict[str, Any],
    crawled_urls: Iterable[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    required = ("id", "prompt", "type", "target_url", "evidence", "draft", "status")
    for key in required:
        if key not in action:
            errors.append(f"missing field: {key}")
    if errors:
        return errors

    if action.get("type") not in ACTION_TYPES:
        errors.append(f"invalid type: {action.get('type')!r}")
    if action.get("status") not in {"draft"}:
        errors.append(f"invalid status: {action.get('status')!r} (draft-only)")
    if not _is_http_url(str(action.get("target_url") or "")):
        errors.append("target_url must be an http(s) URL")
    if not str(action.get("prompt") or "").strip():
        errors.append("prompt must not be empty")
    if not str(action.get("draft") or "").strip():
        errors.append("draft must not be empty")
    if not str(action.get("diagnosis") or "").strip():
        errors.append("diagnosis must not be empty")

    evidence = action.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        errors.append("evidence must be a non-empty list")
        evidence = []
    crawled = {str(u).rstrip("/") for u in (crawled_urls or [])}
    for idx, item in enumerate(evidence):
        if not isinstance(item, dict):
            errors.append(f"evidence[{idx}] must be an object")
            continue
        url = str(item.get("url") or "")
        if not _is_http_url(url):
            errors.append(f"evidence[{idx}].url must be an http(s) URL")
        elif crawled and url.rstrip("/") not in crawled:
            errors.append(f"evidence[{idx}].url was not crawled: {url}")
        if int(item.get("status_code") or 0) >= 400:
            errors.append(f"evidence[{idx}].url is not live: HTTP {item.get('status_code')}")
        if not str(item.get("quote") or "").strip():
            errors.append(f"evidence[{idx}].quote must not be empty")
        if not str(item.get("has") or "").strip():
            errors.append(f"evidence[{idx}].has must not be empty")
        if not str(item.get("we_lack") or "").strip():
            errors.append(f"evidence[{idx}].we_lack must not be empty")

    return errors


def validate_actions(result: AnalysisResult, crawled_urls: Iterable[str] | None = None) -> None:
    if not result.actions:
        raise ActionValidationError("analysis produced zero actions; no evidence-backed action is available")
    seen: set[str] = set()
    for action in result.actions:
        if action.id in seen:
            raise ActionValidationError(f"duplicate action id: {action.id}")
        seen.add(action.id)
        errors = validate_action_dict(action.to_dict(), crawled_urls=crawled_urls)
        if errors:
            raise ActionValidationError(f"{action.id}: {'; '.join(errors)}")


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_actions_json(path: Path, result: AnalysisResult) -> None:
    payload = result.to_dict()
    _write_text_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def write_run_artifacts(
    out_dir: Path,
    result: AnalysisResult,
    report_markdown: str,
    evidence_payload: dict[str, Any] | None = None,
) -> dict[str, Path]:
    """Write an immutable run directory plus a `latest` copy."""
    out_dir.mkdir(parents=True, exist_ok=True)
    run_dir = out_dir / "runs" / result.run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    actions_path = run_dir / "actions.json"
    report_path = run_dir / "report.md"
    evidence_path = run_dir / "evidence.json"
    run_path = run_dir / "run.json"

    write_actions_json(actions_path, result)
    _write_text_atomic(report_path, report_markdown)
    _write_text_atomic(
        evidence_path,
        json.dumps(evidence_payload or {}, indent=2, ensure_ascii=False) + "\n",
    )
    _write_text_atomic(run_path, json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n")

    latest = out_dir / "latest"
    tmp_latest = out_dir / ".latest.tmp"
    if tmp_latest.exists() or tmp_latest.is_symlink():
        tmp_latest.unlink()
    try:
        tmp_latest.symlink_to(Path("runs") / result.run_id, target_is_directory=True)
        if latest.exists() or latest.is_symlink():
            if latest.is_symlink() or latest.is_file():
                latest.unlink()
            else:
                shutil.rmtree(latest)
        tmp_latest.replace(latest)
    except OSError:
        # Filesystems without reliable symlinks: copy the three public files.
        if tmp_latest.exists() or tmp_latest.is_symlink():
            tmp_latest.unlink()
        latest.mkdir(parents=True, exist_ok=True)
        for name in ("actions.json", "report.md", "evidence.json", "run.json"):
            shutil.copy2(run_dir / name, latest / name)

    # A stable, non-symlink copy for tools that cannot read symlinks.
    latest_files = out_dir / "latest-files"
    latest_files.mkdir(parents=True, exist_ok=True)
    for name in ("actions.json", "report.md", "evidence.json", "run.json"):
        shutil.copy2(run_dir / name, latest_files / name)

    return {
        "run_dir": run_dir,
        "actions": actions_path,
        "report": report_path,
        "evidence": evidence_path,
        "run": run_path,
        "latest": latest,
    }


def load_actions(path: Path) -> dict[str, Any]:
    """Read actions.json in either the object or plain-list shape."""
    if not path.exists():
        return {"schema_version": 1, "actions": [], "missing": True, "path": str(path)}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return {"schema_version": 1, "actions": raw, "path": str(path)}
    if isinstance(raw, dict):
        raw.setdefault("actions", [])
        raw.setdefault("schema_version", 1)
        raw["path"] = str(path)
        return raw
    raise ValueError(f"Unsupported actions file shape: {type(raw).__name__}")


def actions_list(path: Path) -> list[dict[str, Any]]:
    payload = load_actions(path)
    return [a for a in payload.get("actions", []) if isinstance(a, dict)]


def actions_by_id(path: Path) -> dict[str, dict[str, Any]]:
    return {str(a.get("id")): a for a in actions_list(path) if a.get("id")}


def evidence_urls(actions: Iterable[Action | dict[str, Any]]) -> list[str]:
    urls: list[str] = []
    for action in actions:
        if isinstance(action, Action):
            urls.extend(e.url for e in action.evidence)
        elif isinstance(action, dict):
            for item in action.get("evidence") or []:
                if isinstance(item, dict) and item.get("url"):
                    urls.append(str(item["url"]))
    return urls


def write_json(path: Path, payload: Any) -> None:
    _write_text_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def validate_actions_file(path: Path) -> list[str]:
    payload = load_actions(path)
    errors: list[str] = []
    for idx, action in enumerate(payload.get("actions") or []):
        if not isinstance(action, dict):
            errors.append(f"actions[{idx}] is not an object")
            continue
        for error in validate_action_dict(action):
            errors.append(f"actions[{idx}]: {error}")
    return errors


def build_evidence(
    url: str,
    title: str,
    citation_count: int,
    quote: str,
    has: str,
    we_lack: str,
    status_code: int = 200,
    domain: str = "",
) -> Evidence:
    return Evidence(
        url=url,
        title=title,
        citation_count=int(citation_count),
        quote=quote.strip(),
        has=has.strip(),
        we_lack=we_lack.strip(),
        status_code=int(status_code),
        domain=domain,
    )


def ensure_out_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def relative_to(path: Path, base: Path) -> str:
    try:
        return os.path.relpath(path, base)
    except ValueError:
        return str(path)
