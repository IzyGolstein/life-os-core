"""Local Plane-shaped asset and comment store for the pilot backend."""

from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import re
import shutil
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from .agent_state import (
    complete_issue_agent_run,
    create_issue_agent_run,
    fail_issue_agent_run,
    get_run,
    is_run_cancel_requested,
    mark_run_running,
    mark_run_canceled,
    queue_issue_agent_run,
)
from .agent_context import build_agent_context_packet, render_agent_context_packet, tenant_project_context_files
from .tenant_store import TENANT_STORE_RELATIVE_DIR

WORKSPACE_SLUG = "life-os"
PROJECT_ID = "life-os-plane"
USER_ID = "life-os-user"
AGENT_USER_ID = "life-os-agent"
DEFAULT_TENANT_ID = "local-default"

ASSET_STATE_RELATIVE_PATH = Path("projects/life-os/artifacts/plane-asset-state.json")
ASSET_FILE_RELATIVE_DIR = Path("projects/life-os/artifacts/plane-assets/files")
MAX_FILE_SIZE = 10_000_000
ASSET_STATE_LOCK = RLock()
ALLOWED_ENTITY_TYPES = {
    "PAGE_DESCRIPTION",
    "COMMENT_DESCRIPTION",
    "ISSUE_ATTACHMENT",
    "ISSUE_DESCRIPTION",
    "PROJECT_COVER",
    "USER_AVATAR",
    "USER_COVER",
    "WORKSPACE_LOGO",
}
IMAGE_ONLY_ENTITY_TYPES = {
    "PROJECT_COVER",
    "USER_AVATAR",
    "USER_COVER",
    "WORKSPACE_LOGO",
}
ALLOWED_MIME_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/gif",
    "application/pdf",
    "text/plain",
    "text/markdown",
}
DANGEROUS_EXTENSIONS = {
    "bat",
    "cmd",
    "com",
    "dll",
    "dmg",
    "exe",
    "js",
    "mjs",
    "ps1",
    "scr",
    "sh",
    "vbs",
}


def handle_asset_get(root: Path, path: str, *, tenant_scope: str | None = None) -> tuple[int, object] | None:
    comments_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/comments/?",
        path,
    )
    if comments_match:
        return 200, comments_as_history(root, comments_match.group(1), PROJECT_ID, tenant_scope=tenant_scope)

    dynamic_comments_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/comments/?",
        path,
    )
    if dynamic_comments_match:
        project_id, issue_id = dynamic_comments_match.groups()
        issue_id = resolve_asset_issue_id(root, issue_id, project_id, tenant_scope=tenant_scope)
        return 200, comments_as_history(root, issue_id, project_id, tenant_scope=tenant_scope)

    issue_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/attachments/?",
        path,
    )
    if issue_match:
        return 200, [issue_attachment_payload(asset) for asset in list_issue_attachments(root, issue_match.group(1))]

    page_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/attachments/?",
        path,
    )
    if page_match:
        return 200, [page_asset_payload(asset) for asset in list_page_assets(root, page_match.group(1))]

    check_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/check/([^/]+)/?", path)
    if check_match:
        return 200, {"exists": asset_exists(root, check_match.group(1))}

    return None


def handle_asset_write(
    root: Path,
    method: str,
    path: str,
    payload: dict[str, Any],
    *,
    tenant_scope: str | None = None,
) -> tuple[int, object] | None:
    project_asset_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/?", path)
    if project_asset_match and method == "POST":
        asset = create_asset(root, payload, project_id=project_asset_match.group(1))
        return 200, signed_upload_payload(asset)

    workspace_asset_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/?", path)
    if workspace_asset_match and method == "POST":
        asset = create_asset(root, payload)
        return 200, signed_upload_payload(asset)

    restore_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/restore/([^/]+)/?", path)
    if restore_match and method == "POST":
        asset = restore_asset(root, restore_match.group(1))
        return 200, {"ok": True, "asset_id": asset["id"], "asset_url": asset_url(asset)}

    issue_attachment_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/attachments/?",
        path,
    )
    if issue_attachment_match and method == "POST":
        issue_id = issue_attachment_match.group(1)
        asset = create_asset(
            root,
            {**payload, "entity_type": "ISSUE_ATTACHMENT", "entity_identifier": issue_id},
            project_id=PROJECT_ID,
            issue_id=issue_id,
        )
        return 200, {**signed_upload_payload(asset), "attachment": issue_attachment_payload(asset)}

    project_asset_status_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/([^/]+)/?", path
    )
    if project_asset_status_match and method == "PATCH":
        mark_asset_uploaded(root, project_asset_status_match.group(2), payload.get("attributes"))
        return 204, {}
    if project_asset_status_match and method == "DELETE":
        delete_asset(root, project_asset_status_match.group(2))
        return 204, {}

    workspace_asset_status_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/([^/]+)/?", path)
    if workspace_asset_status_match and method == "PATCH":
        mark_asset_uploaded(root, workspace_asset_status_match.group(1), payload.get("attributes"))
        return 204, {}
    if workspace_asset_status_match and method == "DELETE":
        delete_asset(root, workspace_asset_status_match.group(1))
        return 204, {}

    issue_attachment_detail_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/attachments/([^/]+)/?",
        path,
    )
    if issue_attachment_detail_match and method == "PATCH":
        mark_asset_uploaded(root, issue_attachment_detail_match.group(2), payload.get("attributes"))
        return 204, {}
    if issue_attachment_detail_match and method == "DELETE":
        delete_asset(root, issue_attachment_detail_match.group(2))
        return 204, {}

    duplicate_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/duplicate-assets/([^/]+)/?", path
    )
    if duplicate_match and method == "POST":
        duplicated = duplicate_asset(root, duplicate_match.group(1), payload)
        return 200, {"asset_id": duplicated["id"]}

    project_bulk_match = re.fullmatch(
        rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/([^/]+)/bulk/?", path
    )
    if project_bulk_match and method == "POST":
        link_assets_to_entity(
            root,
            list(payload.get("asset_ids") or []),
            project_bulk_match.group(2),
            project_id=project_bulk_match.group(1),
        )
        return 204, {}

    workspace_bulk_match = re.fullmatch(rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/([^/]+)/bulk/?", path)
    if workspace_bulk_match and method == "POST":
        link_assets_to_entity(root, list(payload.get("asset_ids") or []), workspace_bulk_match.group(1))
        return 204, {}

    comments_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/comments/?",
        path,
    )
    if comments_match and method == "GET":
        return 200, comments_as_history(root, comments_match.group(1), PROJECT_ID, tenant_scope=tenant_scope)
    if comments_match and method == "POST":
        comment = create_comment(root, comments_match.group(1), {**payload, "project_id": PROJECT_ID, "tenant_id": tenant_scope or ""})
        maybe_create_agent_mention_response(root, comments_match.group(1), comment)
        return 200, comment_payload(comment)

    dynamic_comments_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/comments/?",
        path,
    )
    if dynamic_comments_match and method == "GET":
        project_id, issue_id = dynamic_comments_match.groups()
        issue_id = resolve_asset_issue_id(root, issue_id, project_id, tenant_scope=tenant_scope)
        return 200, comments_as_history(root, issue_id, project_id, tenant_scope=tenant_scope)
    if dynamic_comments_match and method == "POST":
        project_id, issue_id = dynamic_comments_match.groups()
        tenant_id = tenant_scope or tenant_scope_for_project(root, project_id)
        issue_id = resolve_asset_issue_id(root, issue_id, project_id, tenant_scope=tenant_id)
        comment_payload_data = {
            **payload,
            "project_id": project_id,
            "tenant_id": tenant_id,
        }
        comment = create_comment(root, issue_id, comment_payload_data)
        maybe_create_agent_mention_response(root, issue_id, comment)
        return 200, comment_payload(comment)

    comment_detail_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/comments/([^/]+)/?",
        path,
    )
    if comment_detail_match and method in {"PATCH", "PUT"}:
        comment = update_comment(root, comment_detail_match.group(2), payload)
        return 200, comment_payload(comment)
    if comment_detail_match and method == "DELETE":
        delete_comment(root, comment_detail_match.group(2))
        return 204, {}

    dynamic_comment_detail_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/comments/([^/]+)/?",
        path,
    )
    if dynamic_comment_detail_match and method in {"PATCH", "PUT"}:
        comment = update_comment(root, dynamic_comment_detail_match.group(3), payload)
        return 200, comment_payload(comment)
    if dynamic_comment_detail_match and method == "DELETE":
        delete_comment(root, dynamic_comment_detail_match.group(3))
        return 204, {}

    return None


def handle_upload_post(root: Path, path: str, file_bytes: bytes) -> tuple[int, object] | None:
    upload_match = re.fullmatch(r"/api/life-os/uploads/([^/]+)/?", path)
    if not upload_match:
        return None
    asset = store_uploaded_asset(root, upload_match.group(1), file_bytes)
    return 204, {"asset_id": asset["id"], "ok": True}


def resolve_download(root: Path, path: str) -> tuple[dict[str, Any], Path, bool] | None:
    life_file_match = re.fullmatch(r"/life-files/(.+)", path)
    if life_file_match:
        file_path = resolve_life_file_path(root, life_file_match.group(1))
        if not file_path:
            return None
        asset = {"attributes": {"name": file_path.name, "type": mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"}}
        return asset, file_path, False
    patterns = [
        (rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/[^/]+/download/([^/]+)/?", True),
        (rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/[^/]+/([^/]+)/?", False),
        (rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/download/([^/]+)/?", True),
        (rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/([^/]+)/?", False),
        (
            rf"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/[^/]+/(?:issues|work-items)/[^/]+/attachments/([^/]+)/?",
            True,
        ),
    ]
    for pattern, force_download in patterns:
        match = re.fullmatch(pattern, path)
        if not match:
            continue
        asset = find_asset(root, match.group(1))
        if not asset or not asset.get("is_uploaded"):
            return None
        file_path = resolve_asset_file_path(root, asset["id"])
        if not file_path.exists():
            return None
        return asset, file_path, force_download
    return None


def resolve_life_file_path(root: Path, raw_relative_path: str) -> Path | None:
    try:
        rel = Path(raw_relative_path)
    except ValueError:
        return None
    if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
        return None
    allowed_prefixes = [
        TENANT_STORE_RELATIVE_DIR,
        Path("projects/life-os/runs"),
        Path("projects/life-os/artifacts"),
        Path("generated"),
    ]
    if not any(relative_path_has_prefix(rel, prefix) for prefix in allowed_prefixes):
        return None
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    if not candidate.exists() or not candidate.is_file():
        return None
    return candidate


def relative_path_has_prefix(rel: Path, prefix: Path) -> bool:
    try:
        rel.relative_to(prefix)
    except ValueError:
        return False
    return True


def create_asset(root: Path, payload: dict[str, Any], project_id: str | None = None, issue_id: str | None = None) -> dict[str, Any]:
    name = sanitize_filename(payload.get("name"))
    mime_type = sanitize_mime_type(payload.get("type"))
    size = parse_size(payload.get("size"))
    entity_type = str(payload.get("entity_type") or "").strip()
    entity_identifier = str(payload.get("entity_identifier") or "").strip()

    if entity_type not in ALLOWED_ENTITY_TYPES:
        raise ValueError("invalid entity type")
    if mime_type not in ALLOWED_MIME_TYPES:
        raise ValueError("invalid file type")
    if entity_type in IMAGE_ONLY_ENTITY_TYPES and not mime_type.startswith("image/"):
        raise ValueError("invalid image asset type")
    if size > MAX_FILE_SIZE:
        raise ValueError("file too large")

    now = utc_now()
    asset_id = str(uuid.uuid4())
    asset = {
        "id": asset_id,
        "attributes": {"name": name, "type": mime_type, "size": size},
        "entity_type": entity_type,
        "entity_identifier": entity_identifier,
        "issue_id": issue_id or (entity_identifier if entity_type == "ISSUE_ATTACHMENT" else ""),
        "comment_id": entity_identifier if entity_type == "COMMENT_DESCRIPTION" else "",
        "page_id": entity_identifier if entity_type == "PAGE_DESCRIPTION" else "",
        "project_id": project_id or "",
        "workspace_slug": WORKSPACE_SLUG,
        "is_uploaded": False,
        "created_at": now,
        "updated_at": now,
        "created_by": USER_ID,
        "updated_by": USER_ID,
    }
    state = load_asset_state(root)
    state["assets"][asset_id] = asset
    save_asset_state(root, state)
    return asset


def store_uploaded_asset(root: Path, asset_id: str, file_bytes: bytes) -> dict[str, Any]:
    if len(file_bytes) > MAX_FILE_SIZE:
        raise ValueError("file too large")
    state = load_asset_state(root)
    asset = state["assets"].get(asset_id)
    if not isinstance(asset, dict):
        raise ValueError("unknown asset")
    expected_size = int(asset.get("attributes", {}).get("size") or 0)
    if expected_size and len(file_bytes) > expected_size:
        raise ValueError("uploaded file is larger than declared size")
    path = asset_file_path(root, asset_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(file_bytes)
    asset["is_uploaded"] = True
    asset["attributes"]["size"] = len(file_bytes)
    asset["updated_at"] = utc_now()
    state["assets"][asset_id] = asset
    save_asset_state(root, state)
    return asset


def mark_asset_uploaded(root: Path, asset_id: str, attributes: Any = None) -> dict[str, Any]:
    state = load_asset_state(root)
    asset = state["assets"].get(asset_id)
    if not isinstance(asset, dict):
        raise ValueError("unknown asset")
    if isinstance(attributes, dict):
        asset["attributes"].update(
            {
                key: value
                for key, value in attributes.items()
                if key in {"name", "type", "size"} and value is not None
            }
        )
    asset["is_uploaded"] = True
    asset["updated_at"] = utc_now()
    state["assets"][asset_id] = asset
    save_asset_state(root, state)
    return asset


def delete_asset(root: Path, asset_id: str) -> None:
    state = load_asset_state(root)
    asset = state["assets"].get(asset_id)
    if isinstance(asset, dict):
        asset["is_deleted"] = True
        asset["deleted_at"] = utc_now()
        asset["updated_at"] = utc_now()
        state["assets"][asset_id] = asset
        save_asset_state(root, state)


def restore_asset(root: Path, asset_id: str) -> dict[str, Any]:
    with ASSET_STATE_LOCK:
        state = load_asset_state(root)
        asset = state["assets"].get(asset_id)
        if not isinstance(asset, dict):
            raise ValueError("unknown asset")
        if not resolve_asset_file_path(root, asset_id).exists():
            raise ValueError("asset file not found")
        asset["is_deleted"] = False
        asset["is_uploaded"] = True
        asset["updated_at"] = utc_now()
        state["assets"][asset_id] = asset
        save_asset_state(root, state)
        return asset


def duplicate_asset(root: Path, asset_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    original = find_asset(root, asset_id)
    if not original:
        raise ValueError("asset not found")
    entity_type = str(payload.get("entity_type") or original.get("entity_type") or "")
    entity_id = str(payload.get("entity_id") or original.get("entity_identifier") or "")
    duplicated = create_asset(
        root,
        {
            "name": original.get("attributes", {}).get("name"),
            "type": original.get("attributes", {}).get("type"),
            "size": original.get("attributes", {}).get("size"),
            "entity_type": entity_type,
            "entity_identifier": entity_id,
        },
        project_id=str(payload.get("project_id") or original.get("project_id") or "") or None,
        issue_id=entity_id if entity_type == "ISSUE_ATTACHMENT" else None,
    )
    source_path = resolve_asset_file_path(root, original["id"])
    if source_path.exists():
        store_uploaded_asset(root, duplicated["id"], source_path.read_bytes())
    return duplicated


def link_assets_to_entity(root: Path, asset_ids: list[Any], entity_id: str, project_id: str | None = None) -> None:
    state = load_asset_state(root)
    for raw_id in asset_ids:
        asset = state["assets"].get(str(raw_id))
        if not isinstance(asset, dict):
            continue
        asset["entity_identifier"] = entity_id
        if asset.get("entity_type") == "PAGE_DESCRIPTION":
            asset["page_id"] = entity_id
        if asset.get("entity_type") == "COMMENT_DESCRIPTION":
            asset["comment_id"] = entity_id
        if asset.get("entity_type") == "ISSUE_ATTACHMENT":
            asset["issue_id"] = entity_id
        if asset.get("entity_type") == "PROJECT_COVER":
            asset["project_id"] = project_id or entity_id
        asset["updated_at"] = utc_now()
        state["assets"][asset["id"]] = asset
    save_asset_state(root, state)


def asset_exists(root: Path, asset_id: str) -> bool:
    asset = find_asset(root, asset_id)
    return bool(asset and asset.get("is_uploaded") and resolve_asset_file_path(root, asset_id).exists())


def find_asset(root: Path, asset_id: str) -> dict[str, Any] | None:
    asset = load_asset_state(root)["assets"].get(asset_id)
    if not isinstance(asset, dict) or asset.get("is_deleted"):
        return None
    return asset


def list_issue_attachments(root: Path, issue_id: str) -> list[dict[str, Any]]:
    assets = load_asset_state(root)["assets"].values()
    return [
        asset
        for asset in assets
        if isinstance(asset, dict)
        and not asset.get("is_deleted")
        and asset.get("is_uploaded")
        and asset.get("entity_type") == "ISSUE_ATTACHMENT"
        and asset.get("issue_id") == issue_id
    ]


def list_page_assets(root: Path, page_id: str) -> list[dict[str, Any]]:
    assets = load_asset_state(root)["assets"].values()
    return [
        asset
        for asset in assets
        if isinstance(asset, dict)
        and not asset.get("is_deleted")
        and asset.get("is_uploaded")
        and asset.get("entity_type") == "PAGE_DESCRIPTION"
        and asset.get("page_id") == page_id
    ]


def attachment_count(root: Path, issue_id: str) -> int:
    return len(list_issue_attachments(root, issue_id))


def signed_upload_payload(asset: dict[str, Any]) -> dict[str, Any]:
    mime_type = str(asset.get("attributes", {}).get("type") or "application/octet-stream")
    return {
        "upload_data": {
            "url": f"/api/life-os/uploads/{asset['id']}/",
            "fields": {
                "Content-Type": mime_type,
                "key": asset["id"],
            },
        },
        "asset_id": asset["id"],
        "asset_url": asset_url(asset),
    }


def issue_attachment_payload(asset: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": asset["id"],
        "attributes": {
            "name": asset.get("attributes", {}).get("name") or "unnamed",
            "type": asset.get("attributes", {}).get("type") or "application/octet-stream",
            "size": int(asset.get("attributes", {}).get("size") or 0),
        },
        "asset_url": asset_url(asset),
        "issue_id": asset.get("issue_id") or asset.get("entity_identifier") or "",
        "created_at": asset.get("created_at") or utc_now(),
        "updated_at": asset.get("updated_at") or utc_now(),
        "created_by": USER_ID,
        "updated_by": USER_ID,
    }


def page_asset_payload(asset: dict[str, Any]) -> dict[str, Any]:
    asset_id = asset["id"]
    return {
        "id": asset_id,
        "attributes": {
            "name": asset.get("attributes", {}).get("name") or "unnamed",
            "type": asset.get("attributes", {}).get("type") or "application/octet-stream",
            "size": int(asset.get("attributes", {}).get("size") or 0),
        },
        "asset_url": asset_url(asset),
        "download_url": f"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/download/{asset_id}/",
        "page_id": asset.get("page_id") or asset.get("entity_identifier") or "",
        "created_at": asset.get("created_at") or utc_now(),
        "updated_at": asset.get("updated_at") or utc_now(),
        "created_by": USER_ID,
        "updated_by": USER_ID,
    }


def asset_url(asset: dict[str, Any]) -> str:
    asset_id = asset["id"]
    if asset.get("entity_type") == "ISSUE_ATTACHMENT":
        issue_id = asset.get("issue_id") or asset.get("entity_identifier") or ""
        return f"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issues/{issue_id}/attachments/{asset_id}/"
    if asset.get("project_id"):
        return f"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/projects/{asset['project_id']}/{asset_id}/"
    return f"/api/assets/v2/workspaces/{WORKSPACE_SLUG}/{asset_id}/"


def create_comment(root: Path, issue_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    state = load_asset_state(root)
    comment_id = str(payload.get("id") or uuid.uuid4())
    now = utc_now()
    comment_html = str(payload.get("comment_html") or "<p></p>")
    comment = {
        "id": comment_id,
        "issue": issue_id,
        "project_id": str(payload.get("project_id") or PROJECT_ID),
        "tenant_id": str(payload.get("tenant_id") or ""),
        "comment_html": comment_html,
        "comment_json": payload.get("comment_json") or {"type": "doc", "content": []},
        "comment_stripped": strip_html(comment_html),
        "attachments": list(payload.get("attachments") or []),
        "access": payload.get("access") or "INTERNAL",
        "created_at": now,
        "updated_at": now,
        "created_by": USER_ID,
        "updated_by": USER_ID,
        "actor": AGENT_USER_ID if is_agent_comment(payload) else USER_ID,
        "external_source": str(payload.get("external_source") or ""),
        "external_id": str(payload.get("external_id") or ""),
    }
    state["comments"][comment_id] = comment
    save_asset_state(root, state)
    return comment


def maybe_create_agent_mention_response(root: Path, issue_id: str, source_comment: dict[str, Any]) -> dict[str, Any] | None:
    if source_comment.get("actor") == AGENT_USER_ID:
        return None
    if not comment_mentions_agent(source_comment):
        return None
    run = create_issue_agent_run(root, issue_id, source_comment, provider="codex_cli")
    if not env_flag("LIFE_OS_DISABLE_AGENT_BACKGROUND"):
        thread = threading.Thread(target=execute_issue_agent_run, args=(root, str(run["id"])), daemon=True)
        thread.start()
    return run


def start_issue_agent_run(root: Path, run_id: str) -> dict[str, Any]:
    current = get_run(root, run_id)
    if str(current.get("status") or "") in {"queued", "running"}:
        return current
    run = queue_issue_agent_run(root, run_id)
    provider = str(run.get("provider") or "codex_cli")
    if provider != "codex_cli":
        fail_issue_agent_run(root, run_id, f"Provider `{provider}` is not executable for headless runs yet.")
        raise ValueError(f"Provider `{provider}` is not executable for headless runs yet.")
    issue_id = str(run.get("issueId") or "")
    run_plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
    create_comment(
        root,
        issue_id,
        {
            "comment_html": (
                "<p><strong>Life OS Agent</strong> run approved.</p>"
                f"<p>Run: <code>{html.escape(run_id)}</code>. Codex is queued by the backend.</p>"
            ),
            "project_id": str(run_plan.get("projectId") or PROJECT_ID),
            "tenant_id": str(run_plan.get("tenantId") or ""),
            "external_source": "life-os-agent-run-start",
            "external_id": run_id,
        },
    )
    if not env_flag("LIFE_OS_DISABLE_AGENT_BACKGROUND"):
        thread = threading.Thread(target=execute_issue_agent_run, args=(root, run_id), daemon=True)
        thread.start()
    return get_run(root, run_id)


def execute_issue_agent_run(root: Path, run_id: str) -> None:
    from .agent_bridge import AgentRunCanceled, run_codex_cli_prompt
    from .pilot_state import load_pilot_state

    try:
        if is_run_cancel_requested(root, run_id):
            mark_run_canceled(root, run_id, error="Run was canceled before provider execution.")
            return
        run = mark_run_running(root, run_id)
        issue_id = str(run.get("issueId") or "")
        run_plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
        tenant_scope = str(run_plan.get("tenantId") or "")
        project_id = str(run_plan.get("projectId") or PROJECT_ID)
        state = load_pilot_state(root, scope=tenant_scope or None)
        issue = next(
            (
                item
                for item in state.get("workItems") or []
                if item.get("id") == issue_id and (item.get("projectId") or PROJECT_ID) == project_id
            ),
            {},
        )
        prompt = build_issue_agent_prompt(
            root,
            issue_id,
            issue if isinstance(issue, dict) else {},
            str(run.get("sourcePrompt") or ""),
            run,
        )
        log_path = ""
        artifacts: list[dict[str, Any]] = []
        if env_flag_default("LIFE_OS_ENABLE_CODEX_CLI", True) and not env_flag("LIFE_OS_AGENT_DRY_RUN"):
            result = run_codex_cli_prompt(
                root,
                "issue-comment",
                prompt,
                sandbox=str(run.get("sandbox") or "workspace-write"),
                cancel_check=lambda: is_run_cancel_requested(root, run_id),
            )
            response = result["response"].strip()
            run_path = result["run_path"]
            log_path = result.get("log_path", "")
            artifacts = [
                {"id": "result", "kind": "result", "label": "Run result", "path": run_path},
            ]
            if log_path:
                artifacts.append({"id": "log", "kind": "log", "label": "Codex transcript", "path": log_path})
        else:
            response = fallback_issue_agent_answer(issue if isinstance(issue, dict) else {}, str(run.get("sourcePrompt") or ""))
            run_path = ""
        response_html = agent_response_html(response, run_id, run_path)
        comment = create_comment(
            root,
            issue_id,
            {
                "comment_html": response_html,
                "project_id": project_id,
                "tenant_id": tenant_scope,
                "external_source": "life-os-agent-run",
                "external_id": run_id,
            },
        )
        complete_issue_agent_run(
            root,
            run_id,
            response=response,
            response_html=response_html,
            run_path=run_path,
            comment_id=str(comment["id"]),
            log_path=log_path,
            artifacts=artifacts,
        )
    except AgentRunCanceled as exc:
        error = str(exc)
        log_path = extract_run_log_path(root, error)
        artifacts = run_failure_artifacts(log_path)
        try:
            run = get_run(root, run_id)
            issue_id = str(run.get("issueId") or "")
            run_plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
            comment = create_comment(
                root,
                issue_id,
                {
                    "comment_html": agent_terminal_error_html("canceled", error, run_id, log_path),
                    "project_id": str(run_plan.get("projectId") or PROJECT_ID),
                    "tenant_id": str(run_plan.get("tenantId") or ""),
                    "external_source": "life-os-agent-run",
                    "external_id": run_id,
                },
            )
            mark_run_canceled(root, run_id, comment_id=str(comment["id"]), error=error, log_path=log_path, artifacts=artifacts)
        except Exception:
            mark_run_canceled(root, run_id, error=error, log_path=log_path, artifacts=artifacts)
    except Exception as exc:  # pragma: no cover - defensive background boundary
        error = str(exc)
        log_path = extract_run_log_path(root, error)
        artifacts = run_failure_artifacts(log_path)
        try:
            run = get_run(root, run_id)
            issue_id = str(run.get("issueId") or "")
            run_plan = run.get("plan") if isinstance(run.get("plan"), dict) else {}
            comment = create_comment(
                root,
                issue_id,
                {
                    "comment_html": agent_terminal_error_html("failed", error, run_id, log_path),
                    "project_id": str(run_plan.get("projectId") or PROJECT_ID),
                    "tenant_id": str(run_plan.get("tenantId") or ""),
                    "external_source": "life-os-agent-run",
                    "external_id": run_id,
                },
            )
            fail_issue_agent_run(root, run_id, error, comment_id=str(comment["id"]), log_path=log_path, artifacts=artifacts)
        except Exception:
            fail_issue_agent_run(root, run_id, error, log_path=log_path, artifacts=artifacts)


def build_issue_agent_prompt(root: Path, issue_id: str, issue: dict[str, Any], user_prompt: str, run: dict[str, Any] | None = None) -> str:
    run_plan = run.get("plan") if isinstance(run, dict) and isinstance(run.get("plan"), dict) else {}
    tenant_id = str(run_plan.get("tenantId") or DEFAULT_TENANT_ID)
    project_id = str(run_plan.get("projectId") or issue.get("project_id") or issue.get("project") or PROJECT_ID)
    comments = comments_as_history(root, issue_id, project_id)
    comment_context = "\n".join(
        f"- {comment.get('actor_detail', {}).get('display_name') or comment.get('actor')}: {comment.get('comment_stripped')}"
        for comment in relevant_issue_comments_for_prompt(comments)[-8:]
    )
    skills = list(run_plan.get("skills") or run.get("skills") or []) if isinstance(run, dict) else []
    skill_context = "\n".join(
        f"- {skill.get('id') or skill.get('name')}: {skill.get('local_path') or ''}"
        for skill in skills
        if isinstance(skill, dict)
    )
    context_query = "\n".join(
        [
            str(issue.get("title") or issue.get("name") or issue_id),
            str(issue.get("description") or ""),
            user_prompt,
        ]
    ).strip()
    context_packet = build_agent_context_packet(
        root,
        surface="issue_comment",
        tenant_id=tenant_id,
        project_id=project_id,
        query=context_query,
        context_profile=run_plan.get("contextProfile") if isinstance(run_plan.get("contextProfile"), str) else None,
        include_project_attachments=issue_prompt_should_include_project_attachments(context_query, run_plan),
    )
    return "\n".join(
        [
            "You are Life OS Agent inside Plane work item comments.",
            "Answer as a concise Plane comment. Use the user's language.",
            "If you edit files, name changed files and exact validation. If you cannot complete the task, name the blocker.",
            "Do not include markdown code fences unless the user explicitly asks for code.",
            "Read the listed Life OS skills before acting when they are relevant.",
            "Web research policy: model decides. If the task depends on current external facts, source links, prices, availability, laws, papers, competitors, or vendors, use web/search/network tools when the runtime provides them.",
            "If the runtime does not provide web/search capability, say that this is a provider/runtime blocker and return a bounded next-step plan; do not pretend the current-source task is complete.",
            "Keep the Plane comment under 900 words unless the ticket explicitly asks for a longer deliverable.",
            "Project files are listed during preflight; do not assume unrelated attachments are task context unless the ticket names them.",
            "",
            f"Work item id: {issue_id}",
            f"Title: {issue.get('title') or issue.get('name') or issue_id}",
            f"Description: {issue.get('description') or '_empty_'}",
            f"Acceptance: {issue.get('acceptance') or '_empty_'}",
            "",
            "Run plan:",
            f"- Provider: {run.get('provider') if isinstance(run, dict) else 'codex_cli'}",
            f"- Sandbox: {run.get('sandbox') if isinstance(run, dict) else 'workspace-write'}",
            f"- Validation: {run_plan.get('validation') or '_smallest relevant validation_'}",
            "",
            "Selected skills:",
            skill_context or "_none_",
            "",
            render_agent_context_packet(context_packet, title="Life OS issue agent context"),
            "",
            "Recent comments:",
            comment_context or "_none_",
            "",
            "User mention:",
            user_prompt or "_empty_",
        ]
    )


def issue_project_context_files(root: Path, project_id: str = PROJECT_ID) -> list[str]:
    return [
        f"{item['filename']} ({item['extraction_status'] or 'stored'})"
        for item in tenant_project_context_files(root, DEFAULT_TENANT_ID, project_id)
        if item.get("filename")
    ]


def issue_prompt_should_include_project_attachments(context_query: str, run_plan: dict[str, Any]) -> bool:
    haystack = f"{context_query}\n{run_plan.get('extraInstructions') or ''}".lower()
    return any(
        token in haystack
        for token in (
            "attachment",
            "attached",
            "project file",
            "project files",
            "file context",
            "pdf",
            "docx",
            "python",
            ".py",
            "script",
            "файл",
            "вложени",
            "прикреп",
        )
    )


def relevant_issue_comments_for_prompt(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    relevant: list[dict[str, Any]] = []
    for comment in comments:
        external_source = str(comment.get("external_source") or "")
        if external_source.startswith("life-os-agent-"):
            continue
        text = str(comment.get("comment_stripped") or "").strip()
        if not text:
            continue
        relevant.append(comment)
    return relevant


def fallback_issue_agent_answer(issue: dict[str, Any], user_prompt: str) -> str:
    title = str(issue.get("title") or issue.get("name") or "this ticket")
    prompt = user_prompt.strip() or "no explicit question"
    return "\n".join(
        [
            f"По тикету `{title}`: я бы сначала сделал короткую проверку постановки задачи.",
            "",
            f"Запрос: {prompt}",
            "",
            "Минимальный следующий шаг: уточнить ожидаемый результат и критерии готовности, затем запускать Codex только с понятным read-only или handoff-контрактом.",
        ]
    )


def agent_response_html(response: str, run_id: str, run_path: str) -> str:
    from .agent_bridge import markdownish_to_html

    meta = f"<p><em>Run: <code>{html.escape(run_id)}</code>"
    if run_path:
        meta += f" · RunResult: <code>{html.escape(run_path)}</code>"
    meta += "</em></p>"
    return "<p><strong>Life OS Agent</strong></p>" + markdownish_to_html(response) + meta


def agent_terminal_error_html(status: str, error: str, run_id: str, log_path: str = "") -> str:
    label = "canceled" if status == "canceled" else "failed"
    lines = [
        f"<p><strong>Life OS Agent</strong> {label}.</p>",
        f"<p>{html.escape(error[:1200])}</p>",
        f"<p><em>Run: <code>{html.escape(run_id)}</code></em></p>",
    ]
    if log_path:
        url = f"/life-files/{html.escape(log_path)}"
        lines.append(f'<p><a href="{url}" target="_blank" rel="noreferrer">Open Codex log</a></p>')
    return "".join(lines)


def extract_run_log_path(root: Path, error: str) -> str:
    for match in re.finditer(r"Transcript:\s*([A-Za-z0-9._/\-]+)", error):
        rel = match.group(1).strip().strip(".,;)")
        if resolve_life_file_path(root, rel):
            return rel
    return ""


def run_failure_artifacts(log_path: str) -> list[dict[str, Any]]:
    if not log_path:
        return []
    return [{"id": "log", "kind": "log", "label": "Codex transcript", "path": log_path}]


def comment_mentions_agent(comment: dict[str, Any]) -> bool:
    raw_html = str(comment.get("comment_html") or "")
    raw_json = json.dumps(comment.get("comment_json") or {}, ensure_ascii=False)
    stripped = str(comment.get("comment_stripped") or "")
    haystack = f"{raw_html}\n{raw_json}\n{stripped}".lower()
    return AGENT_USER_ID in haystack or "@life os agent" in haystack or "life os agent" in haystack


def env_flag(name: str) -> bool:
    import os

    return str(os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def env_flag_default(name: str, default: bool) -> bool:
    import os

    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def update_comment(root: Path, comment_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    state = load_asset_state(root)
    current = state["comments"].get(comment_id)
    if not isinstance(current, dict):
        raise ValueError("unknown comment")
    if "comment_html" in payload:
        current["comment_html"] = str(payload.get("comment_html") or "<p></p>")
        current["comment_stripped"] = strip_html(current["comment_html"])
    if "comment_json" in payload:
        current["comment_json"] = payload.get("comment_json") or {"type": "doc", "content": []}
    if "attachments" in payload:
        current["attachments"] = list(payload.get("attachments") or [])
    current["updated_at"] = utc_now()
    state["comments"][comment_id] = current
    save_asset_state(root, state)
    return current


def delete_comment(root: Path, comment_id: str) -> None:
    state = load_asset_state(root)
    comment = state["comments"].get(comment_id)
    if isinstance(comment, dict):
        comment["is_deleted"] = True
        comment["updated_at"] = utc_now()
        state["comments"][comment_id] = comment
        save_asset_state(root, state)


def list_comments(
    root: Path,
    issue_id: str,
    project_id: str | None = None,
    *,
    tenant_scope: str | None = None,
) -> list[dict[str, Any]]:
    comments = load_asset_state(root)["comments"].values()
    return [
        comment
        for comment in comments
        if isinstance(comment, dict) and not comment.get("is_deleted") and comment.get("issue") == issue_id
        and (project_id is None or str(comment.get("project_id") or PROJECT_ID) == project_id)
        and (tenant_scope is None or str(comment.get("tenant_id") or "") == tenant_scope)
    ]


def comment_payload(comment: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    actor = str(comment.get("actor") or USER_ID)
    actor_detail = agent_lite() if actor == AGENT_USER_ID else user_lite()
    project_id = str(comment.get("project_id") or PROJECT_ID)
    return {
        "id": comment["id"],
        "workspace": "life-os-workspace",
        "workspace_detail": {"id": "life-os-workspace", "name": "Life OS", "slug": WORKSPACE_SLUG},
        "project": project_id,
        "project_detail": {"id": project_id, "identifier": project_id.upper()[:12], "name": project_id},
        "issue": comment["issue"],
        "issue_detail": {"id": comment["issue"], "name": comment["issue"], "sequence_id": 0},
        "actor": actor,
        "actor_detail": actor_detail,
        "created_at": comment.get("created_at") or now,
        "updated_at": comment.get("updated_at") or now,
        "created_by": USER_ID,
        "updated_by": USER_ID,
        "attachments": comment.get("attachments") or [],
        "comment_reactions": [],
        "comment_stripped": comment.get("comment_stripped") or strip_html(comment.get("comment_html") or ""),
        "comment_html": comment.get("comment_html") or "<p></p>",
        "comment_json": comment.get("comment_json") or {"type": "doc", "content": []},
        "external_id": comment.get("external_id") or None,
        "external_source": comment.get("external_source") or None,
        "access": comment.get("access") or "INTERNAL",
        "is_member": True,
        "activity_type": "COMMENT",
    }


def comments_as_history(
    root: Path,
    issue_id: str,
    project_id: str | None = None,
    *,
    tenant_scope: str | None = None,
) -> list[dict[str, Any]]:
    return [comment_payload(comment) for comment in list_comments(root, issue_id, project_id, tenant_scope=tenant_scope)]


def resolve_asset_issue_id(root: Path, issue_id: str, project_id: str, *, tenant_scope: str | None = None) -> str:
    """Map Plane display ids such as KAVALERS-3 to stored issue ids for comments."""

    requested = str(issue_id or "").strip()
    if not requested:
        return requested
    from .pilot_state import load_pilot_state

    state = load_pilot_state(root, scope=tenant_scope or None)
    for item in state.get("workItems") or []:
        if (
            isinstance(item, dict)
            and str(item.get("id") or "") == requested
            and str(item.get("projectId") or item.get("project_id") or PROJECT_ID) == project_id
        ):
            return requested
    display_match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)-(\d+)", requested)
    if not display_match:
        return requested
    identifier, sequence = display_match.groups()
    if not project_identifier_matches(state, project_id, identifier):
        return requested
    for item in state.get("workItems") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("projectId") or item.get("project_id") or PROJECT_ID) != project_id:
            continue
        item_sequence = str(item.get("sequence_id") or issue_sequence_from_asset_id(str(item.get("id") or "")) or "")
        if item_sequence == sequence:
            return str(item.get("id") or requested)
    return requested


def issue_sequence_from_asset_id(issue_id: str) -> int | None:
    match = re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*-(\d+)", str(issue_id or ""))
    if not match:
        return None
    return int(match.group(1))


def project_identifier_matches(state: dict[str, Any], project_id: str, identifier: str) -> bool:
    expected = re.sub(r"[^A-Z0-9_-]+", "", str(identifier or "").upper())
    projects: list[dict[str, Any]] = []
    if isinstance(state.get("project"), dict):
        projects.append(state["project"])
    projects.extend(project for project in state.get("createdProjects") or [] if isinstance(project, dict))
    return any(
        str(project.get("id") or "") == project_id
        and re.sub(r"[^A-Z0-9_-]+", "", str(project.get("identifier") or "").upper()) == expected
        for project in projects
    )


def tenant_scope_for_project(root: Path, project_id: str) -> str:
    if project_id == PROJECT_ID:
        return ""
    tenants_dir = root / TENANT_STORE_RELATIVE_DIR
    if not tenants_dir.exists():
        return ""
    for state_path in tenants_dir.glob("*/plane-pilot-state.json"):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        candidates = []
        project = state.get("project")
        if isinstance(project, dict):
            candidates.append(project)
        candidates.extend(item for item in state.get("createdProjects") or [] if isinstance(item, dict))
        if any(str(item.get("id") or "") == project_id for item in candidates):
            return state_path.parent.name
    return ""


def is_agent_comment(payload: dict[str, Any]) -> bool:
    return str(payload.get("external_source") or "").startswith("life-os-")


def agent_lite() -> dict[str, Any]:
    return {
        "id": AGENT_USER_ID,
        "avatar_url": "",
        "display_name": "Life OS Agent",
        "email": "agent@life-os.local",
        "first_name": "Life OS",
        "last_name": "Agent",
        "is_bot": True,
    }


def load_asset_state(root: Path) -> dict[str, Any]:
    path = asset_state_path(root)
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
    else:
        state = {}
    assets = state.get("assets") if isinstance(state.get("assets"), dict) else {}
    comments = state.get("comments") if isinstance(state.get("comments"), dict) else {}
    return {"assets": assets, "comments": comments, "updatedAt": state.get("updatedAt") or utc_now()}


def save_asset_state(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    with ASSET_STATE_LOCK:
        normalized = {
            "assets": state.get("assets") if isinstance(state.get("assets"), dict) else {},
            "comments": state.get("comments") if isinstance(state.get("comments"), dict) else {},
            "updatedAt": utc_now(),
        }
        path = asset_state_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{id(normalized)}.tmp")
        tmp_path.write_text(
            json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(path)
        return normalized


def asset_state_path(root: Path) -> Path:
    return root / ASSET_STATE_RELATIVE_PATH


def asset_file_path(root: Path, asset_id: str) -> Path:
    return root / ASSET_FILE_RELATIVE_DIR / safe_asset_id(asset_id)


def resolve_asset_file_path(root: Path, asset_id: str) -> Path:
    path = asset_file_path(root, asset_id)
    if path.exists():
        return path
    legacy_path = legacy_asset_file_path(root, asset_id)
    if legacy_path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(legacy_path, path)
            return path
        except OSError:
            return legacy_path
    return path


def legacy_asset_file_path(root: Path, asset_id: str) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "life-os-plane-assets" / digest / safe_asset_id(asset_id)


def safe_asset_id(asset_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "", asset_id) or "unknown"


def sanitize_filename(value: Any) -> str:
    filename = str(value or "").replace("\x00", "").strip()
    if not filename:
        raise ValueError("filename is required")
    if filename.startswith(".") or "/" in filename or "\\" in filename:
        raise ValueError("invalid filename")
    parts = filename.split(".")
    if len(parts) >= 3 and parts[-2].lower() in DANGEROUS_EXTENSIONS:
        raise ValueError("suspicious filename")
    if parts[-1].lower() in DANGEROUS_EXTENSIONS:
        raise ValueError("dangerous file extension")
    return filename[:180]


def sanitize_mime_type(value: Any) -> str:
    text = str(value or "").replace("\x00", "").strip().lower()
    return text[:120]


def parse_size(value: Any) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        raise ValueError("invalid file size") from None
    if size < 0:
        raise ValueError("invalid file size")
    return size


def strip_html(value: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


def user_lite() -> dict[str, Any]:
    return {
        "id": USER_ID,
        "avatar_url": "",
        "display_name": "Alex",
        "email": "alex@life-os.local",
        "first_name": "Alex",
        "last_name": "",
        "is_bot": False,
    }


def content_type_for(asset: dict[str, Any], path: Path) -> str:
    return str(asset.get("attributes", {}).get("type") or mimetypes.guess_type(path.name)[0] or "application/octet-stream")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
