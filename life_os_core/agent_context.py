"""Shared Life OS agent context packets for Plane surfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .context import preview_context
from .tenant_store import render_tenant_project_context, tenant_context_preview


def build_agent_context_packet(
    root: Path,
    *,
    surface: str,
    tenant_id: str,
    project_id: str,
    query: str,
    context_profile: str | None = None,
    max_project_chars: int = 7000,
    include_project_attachments: bool = True,
) -> dict[str, Any]:
    preview = preview_context(root, query, context_profile)
    return {
        "schema_version": "life-os-agent-context/v1",
        "surface": surface,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "query": query,
        "context_profile": preview.profile,
        "included_context": list(preview.included),
        "excluded_context": list(preview.excluded),
        "project_context_files": tenant_project_context_files(root, tenant_id, project_id) if include_project_attachments else [],
        "tenant_project_context": render_tenant_project_context(
            root,
            tenant_id,
            project_id,
            max_chars=max_project_chars,
            include_attachments=include_project_attachments,
        )
        if tenant_id and project_id
        else "_none_",
    }


def render_agent_context_packet(packet: dict[str, Any], *, title: str) -> str:
    return "\n".join(
        [
            f"AgentContextPacket: {title}",
            f"Schema: {packet.get('schema_version') or 'life-os-agent-context/v1'}",
            f"Surface: {packet.get('surface') or '_unknown_'}",
            f"Tenant id: {packet.get('tenant_id') or '_none_'}",
            f"Project id: {packet.get('project_id') or '_none_'}",
            f"Context profile: {packet.get('context_profile') or '_none_'}",
            "",
            "## Project context files",
            render_project_context_files(packet.get("project_context_files")),
            "",
            "## Included Life OS context preview",
            render_included_context(packet.get("included_context")),
            "",
            "## Excluded Life OS context preview",
            render_excluded_context(packet.get("excluded_context")),
            "",
            "## Tenant project knowledge",
            str(packet.get("tenant_project_context") or "_none_"),
        ]
    ).strip()


def render_project_context_files(value: Any) -> str:
    files = value if isinstance(value, list) else []
    rows = []
    for item in files[:12]:
        if not isinstance(item, dict):
            continue
        rows.append(
            "- "
            + " | ".join(
                [
                    str(item.get("filename") or "attachment"),
                    str(item.get("content_type") or "application/octet-stream"),
                    str(item.get("extraction_status") or "stored"),
                    str(item.get("context_path") or item.get("stored_path") or ""),
                ]
            )
        )
    return "\n".join(rows) if rows else "_none_"


def render_included_context(value: Any) -> str:
    items = value if isinstance(value, list) else []
    rows = []
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        path = item.get("new_path") or item.get("old_path") or item.get("path") or "_unknown_"
        reason = item.get("reason") or ""
        rows.append(f"- {path}: {reason}")
    return "\n".join(rows) if rows else "_none_"


def render_excluded_context(value: Any) -> str:
    items = value if isinstance(value, list) else []
    rows = []
    for item in items[:8]:
        if not isinstance(item, dict):
            continue
        path = item.get("path") or item.get("new_path") or item.get("old_path") or "_unknown_"
        reason = item.get("reason") or ""
        rows.append(f"- {path}: {reason}")
    return "\n".join(rows) if rows else "_none_"


def tenant_project_context_files(root: Path, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
    if not tenant_id or not project_id:
        return []
    try:
        preview = tenant_context_preview(root, {"tenant_id": tenant_id, "project_id": project_id})
    except ValueError:
        return []
    files = []
    for attachment in list(preview.get("attachments") or [])[:12]:
        if not isinstance(attachment, dict):
            continue
        filename = str(attachment.get("filename") or "").strip()
        if not filename:
            continue
        files.append(
            {
                "filename": filename,
                "content_type": str(attachment.get("content_type") or "application/octet-stream"),
                "extraction_status": str(attachment.get("extraction_status") or "stored"),
                "context_path": str(attachment.get("extracted_text_path") or attachment.get("stored_path") or ""),
                "stored_path": str(attachment.get("stored_path") or ""),
            }
        )
    return files
