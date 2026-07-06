"""File-backed pilot state for the Plane UI integration."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from .providers import preview_provider
from .tenant_store import TENANT_STORE_RELATIVE_DIR

STATE_RELATIVE_PATH = Path("projects/life-os/artifacts/plane-pilot-state.json")
STATE_LOCK = RLock()

WORK_STATUSES = {"Backlog", "Ready", "Running", "Review", "Done"}
WIKI_STATUSES = {"Draft", "Active", "Archived"}
RUN_STATUSES = {"Draft", "Ready", "Running", "Needs review", "Done"}
PRIORITIES = {"High", "Medium", "Low"}
PROVIDERS = {"codex_cli", "claude_code"}


DEFAULT_STATE: dict[str, Any] = {
    "project": {
        "id": "life-os-plane",
        "name": "Life OS Plane",
        "workspace": "Life OS",
        "description": "Plane-first control surface for Markdown memory, tasks, and agent handoffs.",
    },
    "workItems": [
        {
            "id": "LIFE-1",
            "title": "Connect Plane work item to Life OS context preview",
            "status": "Ready",
            "priority": "High",
            "provider": "codex_cli",
            "assigneeIds": [],
            "externalId": "life_os_plane_context_preview",
            "contextQuery": "Запусти Codex по backend repo для Life OS Plane integration",
            "description": "Use one Plane work item as the UI shell. Before an agent run, ask Life OS backend which context would be included.",
            "acceptance": "Selected item shows ContextMap preview from backend and excludes archive/personal context by default.",
            "linkedWikiPageId": "WIKI-1",
        },
        {
            "id": "LIFE-2",
            "title": "Prepare Codex and Claude handoff panel in Plane",
            "status": "Review",
            "priority": "Medium",
            "provider": "claude_code",
            "assigneeIds": [],
            "externalId": "life_os_provider_handoff_panel",
            "contextQuery": "Подготовь безопасный handoff для Codex и Claude Code через Plane work item",
            "description": "Show local provider readiness and dry-run launch contract. Browser JavaScript must not execute shell.",
            "acceptance": "Provider panel shows Codex/Claude readiness and keeps execution behind Life OS backend.",
            "linkedWikiPageId": "WIKI-2",
        },
    ],
    "wikiPages": [
        {
            "id": "WIKI-1",
            "title": "Plane integration contract",
            "status": "Active",
            "sourcePath": "projects/life-os/architecture/2026-06-03-markdown-core-plane-integration-master-plan.md",
            "body": "Plane is the primary UI. Markdown/Git remains the durable memory layer. The browser previews context and run contracts; execution stays behind the Life OS backend.",
        },
        {
            "id": "WIKI-2",
            "title": "Codex and Claude handoff notes",
            "status": "Draft",
            "sourcePath": "projects/life-os/backend-documentation.md",
            "body": "Provider launch is dry-run first. A work item creates a handoff packet, then Codex or Claude Code can execute through the backend with explicit approval and audit trail.",
        },
    ],
    "agentRuns": [
        {
            "id": "RUN-1",
            "workItemId": "LIFE-1",
            "title": "Context preview dry run",
            "provider": "codex_cli",
            "status": "Ready",
            "mode": "dry_run",
            "summary": "Preview which Markdown files would be attached before Codex receives the work item.",
            "commandPreview": ["codex", "exec", "--sandbox", "workspace-write", "--", "Read LIFE-1 and produce a bounded result."],
        }
    ],
}


def load_pilot_state(root: Path, *, scope: str | None = None) -> dict[str, Any]:
    path = pilot_state_path(root, scope=scope)
    if path.exists():
        state = load_json_object(path)
    else:
        state = deepcopy(DEFAULT_STATE)
    return normalize_state(state)


def upsert_pilot_item(root: Path, collection: str, item: dict[str, Any], *, scope: str | None = None) -> dict[str, Any]:
    with STATE_LOCK:
        state = load_pilot_state(root, scope=scope)
        key, prefix = collection_contract(collection)
        existing_items = state[key]
        assert isinstance(existing_items, list)

        incoming = sanitize_item(collection, item)
        item_id = incoming.get("id") or next_id(existing_items, prefix)
        now = utc_now()
        current = next((entry for entry in existing_items if entry.get("id") == item_id), None)
        merged = {**current, **incoming} if isinstance(current, dict) else incoming
        merged["id"] = item_id
        merged["createdAt"] = merged.get("createdAt") or now
        merged["updatedAt"] = now

        if current:
            index = existing_items.index(current)
            existing_items[index] = merged
        else:
            existing_items.insert(0, merged)

        state["updatedAt"] = now
        return save_pilot_state(root, state, scope=scope)


def prepare_agent_run(root: Path, work_item_id: str, *, scope: str | None = None) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    work_items = state["workItems"]
    assert isinstance(work_items, list)
    work_item = next((entry for entry in work_items if entry.get("id") == work_item_id), None)
    if not isinstance(work_item, dict):
        raise ValueError(f"Unknown work item: {work_item_id}")

    provider = str(work_item.get("provider") or "codex_cli")
    preview = preview_provider(provider, root, str(work_item.get("externalId") or work_item_id))
    run = {
        "id": next_id(state["agentRuns"], "RUN"),
        "workItemId": work_item_id,
        "title": f"Prepare {preview.provider} for {work_item_id}",
        "provider": preview.provider,
        "status": "Ready",
        "mode": preview.launch_mode,
        "summary": f"Dry-run handoff for {work_item.get('title') or work_item_id}. Execution is not started from the browser.",
        "commandPreview": preview.command_preview,
    }
    return upsert_pilot_item(root, "agentRuns", run, scope=scope)


def pilot_state_path(root: Path, *, scope: str | None = None) -> Path:
    safe_scope = normalize_scope(scope)
    if safe_scope:
        return root / TENANT_STORE_RELATIVE_DIR / safe_scope / "plane-pilot-state.json"
    return root / STATE_RELATIVE_PATH


def save_pilot_state(root: Path, state: dict[str, Any], *, scope: str | None = None) -> dict[str, Any]:
    with STATE_LOCK:
        normalized = normalize_state(state)
        path = pilot_state_path(root, scope=scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{id(normalized)}.tmp")
        tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp_path.replace(path)
        return normalized


def normalize_scope(scope: str | None) -> str:
    text = str(scope or "").strip()
    if not text:
        return ""
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-")
    if not text or text in {".", ".."}:
        return ""
    return text[:80]


def load_json_object(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        state = json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        state, end = decoder.raw_decode(text)
        if text[end:].strip():
            cleaned = normalize_state(state)
            path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return cleaned
    if not isinstance(state, dict):
        raise ValueError("pilot state must be a JSON object")
    return state


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    normalized = deepcopy(DEFAULT_STATE)
    normalized.update({key: value for key, value in state.items() if key not in {"workItems", "wikiPages", "agentRuns"}})
    normalized["workItems"] = [sanitize_item("workItems", item) for item in list(state.get("workItems") or DEFAULT_STATE["workItems"])]
    normalized["wikiPages"] = [sanitize_item("wikiPages", item) for item in list(state.get("wikiPages") or DEFAULT_STATE["wikiPages"])]
    normalized["agentRuns"] = [sanitize_item("agentRuns", item) for item in list(state.get("agentRuns") or DEFAULT_STATE["agentRuns"])]
    normalized["updatedAt"] = state.get("updatedAt") or utc_now()
    return normalized


def sanitize_item(collection: str, item: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("item must be an object")
    if collection == "workItems":
        sanitized = {
            "id": clean_text(item.get("id"), 40),
            "projectId": clean_text(item.get("projectId") or item.get("project_id"), 80),
            "title": require_text(item.get("title"), "title", 180),
            "status": choice(item.get("status"), WORK_STATUSES, "Ready"),
            "priority": choice(item.get("priority"), PRIORITIES, "Medium"),
            "provider": choice(item.get("provider"), PROVIDERS, "codex_cli"),
            "assigneeIds": clean_string_list(item.get("assigneeIds"), 20, 80),
            "labelIds": clean_string_list(item.get("labelIds") or item.get("label_ids"), 80, 40),
            "externalId": clean_text(item.get("externalId"), 120),
            "contextQuery": clean_text(item.get("contextQuery"), 1000),
            "description": clean_text(item.get("description"), 8000),
            "acceptance": clean_text(item.get("acceptance"), 4000),
            "linkedWikiPageId": clean_text(item.get("linkedWikiPageId"), 40),
        }
    elif collection == "wikiPages":
        sanitized = {
            "id": clean_text(item.get("id"), 40),
            "projectId": clean_text(item.get("projectId") or item.get("project_id"), 80),
            "title": require_text(item.get("title"), "title", 180),
            "status": choice(item.get("status"), WIKI_STATUSES, "Draft"),
            "sourcePath": clean_text(item.get("sourcePath"), 300),
            "body": clean_text(item.get("body"), 60_000),
            "bodyHtml": clean_text(item.get("bodyHtml"), 120_000),
            "bodyJson": clean_json_object(item.get("bodyJson"), 120_000),
        }
    elif collection == "agentRuns":
        sanitized = {
            "id": clean_text(item.get("id"), 40),
            "workItemId": clean_text(item.get("workItemId"), 40),
            "title": require_text(item.get("title"), "title", 180),
            "provider": choice(item.get("provider"), PROVIDERS, "codex_cli"),
            "status": choice(item.get("status"), RUN_STATUSES, "Draft"),
            "mode": clean_text(item.get("mode"), 80),
            "summary": clean_text(item.get("summary"), 8000),
            "commandPreview": [clean_text(part, 300) for part in list(item.get("commandPreview") or [])[:20]],
        }
    else:
        raise ValueError(f"Unknown collection: {collection}")

    for key in ("createdAt", "updatedAt", "archivedAt", "deletedAt"):
        if key in item:
            sanitized[key] = clean_text(item.get(key), 40)
    return sanitized


def collection_contract(collection: str) -> tuple[str, str]:
    if collection == "workItems":
        return "workItems", "LIFE"
    if collection == "wikiPages":
        return "wikiPages", "WIKI"
    if collection == "agentRuns":
        return "agentRuns", "RUN"
    raise ValueError(f"Unknown collection: {collection}")


def clean_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()[:limit]


def clean_string_list(value: Any, item_limit: int, max_items: int) -> list[str]:
    if not isinstance(value, list):
        return []
    cleaned: list[str] = []
    for item in value[:max_items]:
        text = clean_text(item, item_limit)
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def clean_json_object(value: Any, limit: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    try:
        serialized = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return {}
    if len(serialized) > limit:
        return {}
    return deepcopy(value)


def require_text(value: Any, field: str, limit: int) -> str:
    text = clean_text(value, limit)
    if not text:
        raise ValueError(f"{field} is required")
    return text


def choice(value: Any, allowed: set[str], fallback: str) -> str:
    text = clean_text(value, 80)
    return text if text in allowed else fallback


def next_id(items: Any, prefix: str) -> str:
    values = []
    for item in items if isinstance(items, list) else []:
        raw_id = str(item.get("id") or "") if isinstance(item, dict) else ""
        if raw_id.startswith(f"{prefix}-"):
            suffix = raw_id.removeprefix(f"{prefix}-")
            if suffix.isdigit():
                values.append(int(suffix))
    return f"{prefix}-{max(values or [0]) + 1}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
