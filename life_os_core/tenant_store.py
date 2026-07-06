"""Tenant-scoped Life OS knowledge storage for production-oriented backend slices."""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any
import zipfile
import xml.etree.ElementTree as ET

TENANT_STORE_RELATIVE_DIR = Path("projects/life-os/artifacts/tenants")
TENANT_STORE_FILENAME = "knowledge-store.json"
MAX_CONTEXT_FILE_SIZE = 10_000_000
TENANT_LOCK = RLock()

ALLOWED_CONTEXT_MIME_TYPES = {
    "application/json",
    "application/msword",
    "application/octet-stream",
    "application/pdf",
    "application/rtf",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/x-ipynb+json",
    "application/x-python-code",
    "image/gif",
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "text/css",
    "text/csv",
    "text/html",
    "text/markdown",
    "text/plain",
    "text/tab-separated-values",
    "text/x-python",
    "text/x-sql",
    "text/yaml",
}
TEXT_CONTEXT_MIME_TYPES = {
    "application/json",
    "application/x-ipynb+json",
    "application/x-python-code",
    "text/css",
    "text/csv",
    "text/html",
    "text/markdown",
    "text/plain",
    "text/tab-separated-values",
    "text/x-python",
    "text/x-sql",
    "text/yaml",
}
TEXT_CONTEXT_EXTENSIONS = {
    "cfg",
    "csv",
    "css",
    "html",
    "ipynb",
    "json",
    "log",
    "md",
    "markdown",
    "py",
    "sql",
    "toml",
    "tsv",
    "txt",
    "yaml",
    "yml",
}
EXTRACTABLE_CONTEXT_MIME_TYPES = {
    "application/pdf",
    "application/rtf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
DANGEROUS_EXTENSIONS = {"bat", "cmd", "com", "dll", "dmg", "exe", "js", "mjs", "ps1", "scr", "sh", "vbs"}


def bootstrap_tenant(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    user_id = normalize_entity_id(payload.get("user_id") or "owner", field="user_id")
    now = utc_now()
    state = load_tenant_state(root, tenant_id)
    state["tenant"].update(
        {
            "id": tenant_id,
            "name": clean_text(payload.get("tenant_name") or payload.get("name"), tenant_id),
            "updated_at": now,
        }
    )
    state["users"][user_id] = {
        "id": user_id,
        "tenant_id": tenant_id,
        "display_name": clean_text(payload.get("display_name"), user_id),
        "role": clean_text(payload.get("role"), "owner"),
        "created_at": state["users"].get(user_id, {}).get("created_at") or now,
        "updated_at": now,
    }
    state["memberships"][user_id] = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "role": clean_text(payload.get("role"), "owner"),
        "updated_at": now,
    }
    if isinstance(payload.get("profile"), dict):
        state["profile"] = profile_record(tenant_id, payload["profile"], now)
    if isinstance(payload.get("project"), dict):
        project = project_record(tenant_id, payload["project"], now)
        state["projects"][project["id"]] = project
    return save_tenant_state(root, tenant_id, state)


def upsert_project(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    now = utc_now()
    state = load_tenant_state(root, tenant_id)
    project = project_record(tenant_id, payload, now)
    existing = state["projects"].get(project["id"])
    if isinstance(existing, dict):
        project["created_at"] = existing.get("created_at") or project["created_at"]
    state["projects"][project["id"]] = project
    save_tenant_state(root, tenant_id, state)
    return {"ok": True, "tenant_id": tenant_id, "project": project}


def upsert_profile(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    now = utc_now()
    state = load_tenant_state(root, tenant_id)
    state["profile"] = profile_record(tenant_id, payload.get("profile") if isinstance(payload.get("profile"), dict) else payload, now)
    save_tenant_state(root, tenant_id, state)
    return {"ok": True, "tenant_id": tenant_id, "profile": state["profile"]}


def ingest_project_file_context(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    project_id = normalize_entity_id(payload.get("project_id"), field="project_id")
    filename = sanitize_filename(payload.get("filename") or payload.get("name"))
    content_type = sanitize_mime_type(payload.get("content_type") or payload.get("type"), filename=filename)
    file_bytes = decode_file_payload(payload)
    if len(file_bytes) > MAX_CONTEXT_FILE_SIZE:
        raise ValueError("file too large")

    state = load_tenant_state(root, tenant_id)
    project = state["projects"].get(project_id)
    if not isinstance(project, dict):
        raise ValueError(f"Unknown project `{project_id}` for tenant `{tenant_id}`")

    now = utc_now()
    attachment_id = f"att-{uuid.uuid4().hex[:12]}"
    file_rel = tenant_file_relative_path(tenant_id, project_id, attachment_id, filename)
    file_path = root / file_rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(file_bytes)

    extracted_text = extract_context_text(content_type, file_bytes)
    extracted_rel = ""
    extraction_status = extraction_status_for(content_type, extracted_text)
    if extracted_text:
        extracted_rel = tenant_extracted_relative_path(tenant_id, project_id, attachment_id)
        extracted_path = root / extracted_rel
        extracted_path.parent.mkdir(parents=True, exist_ok=True)
        extracted_path.write_text(render_source_packet(payload, tenant_id, project_id, filename, extracted_text), encoding="utf-8")

    attachment = {
        "id": attachment_id,
        "type": "attachment",
        "tenant_id": tenant_id,
        "project_id": project_id,
        "filename": filename,
        "content_type": content_type,
        "size": len(file_bytes),
        "stored_path": file_rel.as_posix(),
        "extracted_text_path": extracted_rel.as_posix() if isinstance(extracted_rel, Path) else extracted_rel,
        "extraction_status": extraction_status,
        "source": payload.get("source") if isinstance(payload.get("source"), dict) else {},
        "created_at": now,
        "updated_at": now,
        "text_preview": extracted_text[:800],
    }
    state["attachments"][attachment_id] = attachment
    save_tenant_state(root, tenant_id, state)
    return {"ok": True, "tenant_id": tenant_id, "project_id": project_id, "attachment": public_attachment_payload(attachment)}


def tenant_context_preview(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    project_id = normalize_entity_id(payload.get("project_id"), field="project_id")
    state = load_tenant_state(root, tenant_id)
    project = state["projects"].get(project_id)
    if not isinstance(project, dict):
        raise ValueError(f"Unknown project `{project_id}` for tenant `{tenant_id}`")
    state = refresh_pending_project_extractions(root, tenant_id, state, project_id)
    attachments = [public_attachment_payload(attachment) for attachment in project_attachments(state, project_id)]
    return {
        "ok": True,
        "tenant_id": tenant_id,
        "project": project,
        "profile": state.get("profile") or {},
        "attachments": attachments,
        "context_files": [
            attachment.get("extracted_text_path") or attachment.get("stored_path")
            for attachment in attachments
            if attachment.get("extraction_status") in {"extracted", "artifact_only", "pending_extraction"}
        ],
        "isolation": "tenant_scoped",
    }


def tenant_storage_status(root: Path) -> dict[str, Any]:
    store_root = root / TENANT_STORE_RELATIVE_DIR
    tenant_ids: list[str] = []
    total_bytes = 0
    file_count = 0
    if store_root.exists():
        for tenant_dir in sorted(item for item in store_root.iterdir() if item.is_dir()):
            tenant_ids.append(tenant_dir.name)
        for path in store_root.rglob("*"):
            if path.is_file():
                file_count += 1
                try:
                    total_bytes += path.stat().st_size
                except OSError:
                    continue
    return {
        "ok": True,
        "backend": "filesystem-json",
        "store_root": TENANT_STORE_RELATIVE_DIR.as_posix(),
        "tenant_count": len(tenant_ids),
        "tenant_ids": tenant_ids,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "portable_units": [
            "tenant JSON stores",
            "tenant files",
            "tenant extracted text",
        ],
        "migration_note": "This backend is low-disk and portable; Postgres/S3 can replace it behind the same tenant-scoped API.",
    }


def render_tenant_project_context(
    root: Path,
    tenant_id: str,
    project_id: str,
    *,
    max_chars: int = 5000,
    include_attachments: bool = True,
) -> str:
    if not tenant_id or not project_id:
        return "_none_"
    try:
        preview = tenant_context_preview(root, {"tenant_id": tenant_id, "project_id": project_id})
    except ValueError as exc:
        return f"_unavailable_: {exc}"
    blocks = [
        f"Tenant id: {preview['tenant_id']}",
        f"Project: {preview['project'].get('title') or preview['project'].get('id')}",
    ]
    profile = preview.get("profile") if isinstance(preview.get("profile"), dict) else {}
    if profile:
        blocks.extend(["", "## Tenant profile", clean_text(profile.get("summary") or profile.get("text"), "")[:1200]])
    attachments = [item for item in preview.get("attachments") or [] if isinstance(item, dict)] if include_attachments else []
    if attachments:
        blocks.append("")
        blocks.append("## Project attachments")
    used = len("\n".join(blocks))
    for attachment in attachments:
        header = f"### {attachment.get('filename')} ({attachment.get('content_type')}, {attachment.get('extraction_status')})"
        snippet = clean_text(attachment.get("text_preview"), "")
        path = str(attachment.get("extracted_text_path") or attachment.get("stored_path") or "")
        chunk = "\n".join([header, f"Path: {path}", snippet or "_no extracted text_"])
        if used + len(chunk) > max_chars:
            blocks.append("...[truncated]")
            break
        blocks.append(chunk)
        used += len(chunk)
    return "\n".join(blocks).strip()


def delete_project_file_context(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(payload.get("tenant_id"), field="tenant_id")
    project_id = normalize_entity_id(payload.get("project_id"), field="project_id")
    attachment_id = sanitize_attachment_id(payload.get("attachment_id"))
    state = load_tenant_state(root, tenant_id)
    attachment = get_project_attachment(state, project_id, attachment_id)
    if not attachment:
        raise ValueError("unknown project attachment")

    for key in ("stored_path", "extracted_text_path"):
        path = resolve_project_attachment_path(root, tenant_id, project_id, attachment, key)
        if path and path.exists() and path.is_file():
            path.unlink()

    state["attachments"].pop(attachment_id, None)
    save_tenant_state(root, tenant_id, state)
    return {"ok": True, "tenant_id": tenant_id, "project_id": project_id, "attachment_id": attachment_id}


def resolve_project_attachment_file(
    root: Path,
    *,
    tenant_id: str,
    project_id: str,
    attachment_id: str,
) -> tuple[dict[str, Any], Path]:
    tenant_id = normalize_entity_id(tenant_id, field="tenant_id")
    project_id = normalize_entity_id(project_id, field="project_id")
    attachment_id = sanitize_attachment_id(attachment_id)
    state = load_tenant_state(root, tenant_id)
    attachment = get_project_attachment(state, project_id, attachment_id)
    if not attachment:
        raise ValueError("unknown project attachment")
    path = resolve_project_attachment_path(root, tenant_id, project_id, attachment, "stored_path")
    if not path or not path.exists() or not path.is_file():
        raise ValueError("project attachment file unavailable")
    return public_attachment_payload(attachment), path


def resolve_project_attachment_text(
    root: Path,
    *,
    tenant_id: str,
    project_id: str,
    attachment_id: str,
) -> tuple[dict[str, Any], Path]:
    tenant_id = normalize_entity_id(tenant_id, field="tenant_id")
    project_id = normalize_entity_id(project_id, field="project_id")
    attachment_id = sanitize_attachment_id(attachment_id)
    state = load_tenant_state(root, tenant_id)
    attachment = get_project_attachment(state, project_id, attachment_id)
    if not attachment:
        raise ValueError("unknown project attachment")
    path = resolve_project_attachment_path(root, tenant_id, project_id, attachment, "extracted_text_path")
    if not path or not path.exists() or not path.is_file():
        raise ValueError("project attachment text unavailable")
    return public_attachment_payload(attachment), path


def public_attachment_payload(attachment: dict[str, Any]) -> dict[str, Any]:
    payload = dict(attachment)
    tenant_id = str(payload.get("tenant_id") or "")
    project_id = str(payload.get("project_id") or "")
    attachment_id = str(payload.get("id") or "")
    if tenant_id and project_id and attachment_id:
        base = f"/api/life-os/knowledge/project-files/{attachment_id}"
        query = f"tenant_id={tenant_id}&project_id={project_id}"
        payload["open_url"] = f"{base}/open?{query}"
        payload["download_url"] = f"{base}/download?{query}"
        if payload.get("extracted_text_path"):
            payload["text_url"] = f"{base}/text?{query}"
    return payload


def get_project_attachment(state: dict[str, Any], project_id: str, attachment_id: str) -> dict[str, Any] | None:
    project = state.get("projects", {}).get(project_id)
    if not isinstance(project, dict):
        raise ValueError(f"Unknown project `{project_id}`")
    attachment = state.get("attachments", {}).get(attachment_id)
    if not isinstance(attachment, dict):
        return None
    if attachment.get("project_id") != project_id or attachment.get("is_deleted"):
        return None
    return attachment


def resolve_project_attachment_path(
    root: Path,
    tenant_id: str,
    project_id: str,
    attachment: dict[str, Any],
    key: str,
) -> Path | None:
    raw_path = clean_text(attachment.get(key), "")
    if not raw_path:
        return None
    rel = Path(raw_path)
    if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
        raise ValueError("invalid project attachment path")
    attachment_id = sanitize_attachment_id(attachment.get("id"))
    allowed_prefix = (
        TENANT_STORE_RELATIVE_DIR / tenant_id / ("files" if key == "stored_path" else "extracted") / project_id
    )
    if key == "stored_path":
        allowed_prefix = allowed_prefix / attachment_id
    try:
        rel.relative_to(allowed_prefix)
    except ValueError as exc:
        raise ValueError("project attachment path is outside attachment scope") from exc
    if key == "extracted_text_path" and rel.name != f"{attachment_id}.md":
        raise ValueError("project attachment extracted path does not match attachment id")
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("project attachment path escapes repository") from exc
    return candidate


def load_tenant_state(root: Path, tenant_id: str) -> dict[str, Any]:
    tenant_id = normalize_entity_id(tenant_id, field="tenant_id")
    path = tenant_state_path(root, tenant_id)
    if not path.exists():
        return empty_tenant_state(tenant_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return empty_tenant_state(tenant_id)
    return normalize_tenant_state(tenant_id, data)


def save_tenant_state(root: Path, tenant_id: str, state: dict[str, Any]) -> dict[str, Any]:
    tenant_id = normalize_entity_id(tenant_id, field="tenant_id")
    with TENANT_LOCK:
        normalized = normalize_tenant_state(tenant_id, state)
        normalized["tenant"]["updated_at"] = utc_now()
        path = tenant_state_path(root, tenant_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{id(normalized)}.tmp")
        tmp_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp_path.replace(path)
        return normalized


def normalize_tenant_state(tenant_id: str, data: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    state = empty_tenant_state(tenant_id)
    state.update({key: data.get(key) for key in state.keys() if key in data})
    if not isinstance(state.get("tenant"), dict):
        state["tenant"] = {}
    state["tenant"].update({"id": tenant_id, "created_at": state["tenant"].get("created_at") or now})
    for key in ("users", "memberships", "projects", "records", "attachments"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("profile"), dict):
        state["profile"] = {}
    state["schema_version"] = "life-os-tenant-knowledge/v1"
    return state


def empty_tenant_state(tenant_id: str) -> dict[str, Any]:
    now = utc_now()
    return {
        "schema_version": "life-os-tenant-knowledge/v1",
        "tenant": {"id": tenant_id, "name": tenant_id, "created_at": now, "updated_at": now},
        "users": {},
        "memberships": {},
        "profile": {},
        "projects": {},
        "records": {},
        "attachments": {},
    }


def tenant_state_path(root: Path, tenant_id: str) -> Path:
    return root / TENANT_STORE_RELATIVE_DIR / normalize_entity_id(tenant_id, field="tenant_id") / TENANT_STORE_FILENAME


def project_attachments(state: dict[str, Any], project_id: str) -> list[dict[str, Any]]:
    return sorted(
        [
            attachment
            for attachment in state.get("attachments", {}).values()
            if isinstance(attachment, dict) and attachment.get("project_id") == project_id and not attachment.get("is_deleted")
        ],
        key=lambda item: str(item.get("created_at") or ""),
    )


def project_record(tenant_id: str, payload: dict[str, Any], now: str) -> dict[str, Any]:
    project_id = normalize_entity_id(payload.get("id") or payload.get("project_id"), field="project_id")
    return {
        "id": project_id,
        "tenant_id": tenant_id,
        "title": clean_text(payload.get("title") or payload.get("name"), project_id),
        "summary": clean_text(payload.get("summary") or payload.get("description"), ""),
        "created_at": clean_text(payload.get("created_at"), now),
        "updated_at": now,
    }


def profile_record(tenant_id: str, payload: dict[str, Any], now: str) -> dict[str, Any]:
    return {
        "id": "profile",
        "type": "profile",
        "tenant_id": tenant_id,
        "display_name": clean_text(payload.get("display_name") or payload.get("name"), ""),
        "summary": clean_text(payload.get("summary") or payload.get("text"), ""),
        "preferences": payload.get("preferences") if isinstance(payload.get("preferences"), dict) else {},
        "created_at": clean_text(payload.get("created_at"), now),
        "updated_at": now,
    }


def render_source_packet(payload: dict[str, Any], tenant_id: str, project_id: str, filename: str, text: str) -> str:
    source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
    source_lines = "\n".join(f"- {key}: {value}" for key, value in sorted(source.items()))
    packet_id = source_packet_id(project_id)
    return "\n".join(
        [
            "---",
            f"id: {packet_id}",
            "type: context",
            "status: active",
            "privacy: sensitive",
            f"updated: {today()}",
            "role: source_text",
            f"tenant_id: {tenant_id}",
            f"project: {project_id}",
            "---",
            "",
            f"# Attached Source: {filename}",
            "",
            "## Source",
            "",
            source_lines or "- surface: project_attachment",
            "",
            "## Extracted Text",
            "",
            text.strip(),
        ]
    )


def source_packet_id(project_id: str) -> str:
    normalized = normalize_entity_id(project_id, field="project_id")
    prefix = re.sub(r"[^a-z0-9_]+", "_", normalized).strip("_") or "project"
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def tenant_file_relative_path(tenant_id: str, project_id: str, attachment_id: str, filename: str) -> Path:
    return TENANT_STORE_RELATIVE_DIR / tenant_id / "files" / project_id / attachment_id / filename


def tenant_extracted_relative_path(tenant_id: str, project_id: str, attachment_id: str) -> Path:
    return TENANT_STORE_RELATIVE_DIR / tenant_id / "extracted" / project_id / f"{attachment_id}.md"


def refresh_pending_project_extractions(root: Path, tenant_id: str, state: dict[str, Any], project_id: str) -> dict[str, Any]:
    changed = False
    for attachment_id, attachment in list(state.get("attachments", {}).items()):
        if not isinstance(attachment, dict) or attachment.get("project_id") != project_id:
            continue
        if attachment.get("extraction_status") != "pending_extraction" or attachment.get("extracted_text_path"):
            continue
        content_type = clean_text(attachment.get("content_type"), "")
        if content_type not in EXTRACTABLE_CONTEXT_MIME_TYPES:
            continue
        stored_path = clean_text(attachment.get("stored_path"), "")
        if not stored_path or Path(stored_path).is_absolute() or ".." in Path(stored_path).parts:
            continue
        path = root / stored_path
        if not path.exists() or not path.is_file() or path.stat().st_size > MAX_CONTEXT_FILE_SIZE:
            continue
        extracted_text = extract_context_text(content_type, path.read_bytes())
        attachment["extraction_status"] = extraction_status_for(content_type, extracted_text)
        attachment["updated_at"] = utc_now()
        if extracted_text:
            filename = clean_text(attachment.get("filename"), path.name)
            extracted_rel = tenant_extracted_relative_path(tenant_id, project_id, str(attachment_id))
            extracted_path = root / extracted_rel
            extracted_path.parent.mkdir(parents=True, exist_ok=True)
            extracted_path.write_text(
                render_source_packet(
                    {"source": attachment.get("source") if isinstance(attachment.get("source"), dict) else {}},
                    tenant_id,
                    project_id,
                    filename,
                    extracted_text,
                ),
                encoding="utf-8",
            )
            attachment["extracted_text_path"] = extracted_rel.as_posix()
            attachment["text_preview"] = extracted_text[:800]
        state["attachments"][attachment_id] = attachment
        changed = True
    if changed:
        return save_tenant_state(root, tenant_id, state)
    return state


def decode_file_payload(payload: dict[str, Any]) -> bytes:
    if isinstance(payload.get("file_bytes"), bytes):
        return payload["file_bytes"]
    if isinstance(payload.get("text"), str):
        return payload["text"].encode("utf-8")
    if isinstance(payload.get("content"), str):
        return payload["content"].encode("utf-8")
    if isinstance(payload.get("content_base64"), str):
        try:
            return base64.b64decode(payload["content_base64"], validate=True)
        except Exception as exc:
            raise ValueError("invalid base64 content") from exc
    raise ValueError("file content is required")


def extract_context_text(content_type: str, file_bytes: bytes) -> str:
    if content_type in TEXT_CONTEXT_MIME_TYPES or content_type.startswith("text/"):
        return normalize_extracted_text(file_bytes.decode("utf-8", errors="replace"))
    if content_type == "application/pdf":
        return extract_pdf_text(file_bytes)
    if content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return extract_docx_text(file_bytes)
    if content_type == "application/rtf":
        return extract_rtf_text(file_bytes)
    return ""


def extract_pdf_text(file_bytes: bytes) -> str:
    text = extract_pdf_with_pdftotext(file_bytes)
    if text:
        return text
    return extract_pdf_literal_text(file_bytes)


def extract_pdf_with_pdftotext(file_bytes: bytes) -> str:
    exe = shutil.which("pdftotext")
    if not exe:
        return ""
    with tempfile.TemporaryDirectory(prefix="life-os-pdf-") as tmp:
        pdf_path = Path(tmp) / "source.pdf"
        pdf_path.write_bytes(file_bytes)
        try:
            completed = subprocess.run(
                [exe, "-layout", str(pdf_path), "-"],
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
    if completed.returncode != 0:
        return ""
    return normalize_extracted_text(completed.stdout)


def extract_pdf_literal_text(file_bytes: bytes) -> str:
    raw = file_bytes.decode("latin-1", errors="ignore")
    tokens: list[str] = []
    for array_body in re.findall(r"\[(.*?)\]\s*TJ", raw, flags=re.S):
        tokens.extend(re.findall(r"\((?:\\.|[^\\()])*\)", array_body, flags=re.S))
    tokens.extend(re.findall(r"\((?:\\.|[^\\()])*\)\s*Tj", raw, flags=re.S))
    strings = [decode_pdf_literal(token[1:-1]) for token in tokens]
    return normalize_extracted_text(" ".join(part for part in strings if part))


def decode_pdf_literal(value: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "\\":
            result.append(char)
            index += 1
            continue
        index += 1
        if index >= len(value):
            break
        escaped = value[index]
        if escaped in {"\\", "(", ")"}:
            result.append(escaped)
        elif escaped == "n":
            result.append("\n")
        elif escaped == "r":
            result.append("\r")
        elif escaped == "t":
            result.append("\t")
        elif escaped == "b":
            result.append("\b")
        elif escaped == "f":
            result.append("\f")
        elif escaped in "\n\r":
            pass
        elif escaped.isdigit() and escaped in "01234567":
            octal = escaped
            for _ in range(2):
                if index + 1 < len(value) and value[index + 1] in "01234567":
                    index += 1
                    octal += value[index]
                else:
                    break
            result.append(chr(int(octal, 8)))
        else:
            result.append(escaped)
        index += 1
    return "".join(result)


def extract_docx_text(file_bytes: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(file_bytes))
    except zipfile.BadZipFile:
        return ""
    with archive:
        names = [
            name
            for name in archive.namelist()
            if name == "word/document.xml"
            or re.fullmatch(r"word/(?:header|footer|footnotes|endnotes|comments)\d*\.xml", name)
        ]
        parts: list[str] = []
        for name in sorted(names, key=lambda item: (item != "word/document.xml", item)):
            try:
                root = ET.fromstring(archive.read(name))
            except (ET.ParseError, KeyError):
                continue
            append_docx_xml_text(root, parts)
    return normalize_extracted_text("".join(parts))


def append_docx_xml_text(node: ET.Element, parts: list[str]) -> None:
    tag = node.tag.rsplit("}", 1)[-1]
    if tag == "t" and node.text:
        parts.append(node.text)
    elif tag == "tab":
        parts.append("\t")
    elif tag in {"br", "cr"}:
        parts.append("\n")
    for child in list(node):
        append_docx_xml_text(child, parts)
    if tag == "p":
        parts.append("\n")


def extract_rtf_text(file_bytes: bytes) -> str:
    text = file_bytes.decode("utf-8", errors="ignore")
    text = re.sub(r"\\'[0-9a-fA-F]{2}", " ", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    text = text.replace("{", " ").replace("}", " ")
    return normalize_extracted_text(text)


def normalize_extracted_text(value: str) -> str:
    text = value.replace("\x00", "").strip()
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extraction_status_for(content_type: str, extracted_text: str) -> str:
    if extracted_text:
        return "extracted"
    if content_type.startswith("image/"):
        return "artifact_only"
    if content_type in EXTRACTABLE_CONTEXT_MIME_TYPES:
        return "extraction_failed"
    return "pending_extraction"


def sanitize_filename(value: object) -> str:
    name = str(value or "attachment").strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9А-Яа-я._ -]+", "-", name).strip(" .-")
    if not name:
        name = "attachment"
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension in DANGEROUS_EXTENSIONS:
        raise ValueError("dangerous file extension")
    return name[:180]


def sanitize_mime_type(value: object, *, filename: str = "") -> str:
    mime_type = str(value or "application/octet-stream").strip().lower()
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    extension_mime_type = mime_type_for_extension(extension) if extension else ""
    if extension and mime_type in {"application/octet-stream", "binary/octet-stream"} and extension not in DANGEROUS_EXTENSIONS:
        return extension_mime_type
    if mime_type not in ALLOWED_CONTEXT_MIME_TYPES:
        if extension and extension not in DANGEROUS_EXTENSIONS and extension_mime_type != "application/octet-stream":
            return extension_mime_type
        raise ValueError("unsupported file type")
    return mime_type


def mime_type_for_extension(extension: str) -> str:
    if extension == "pdf":
        return "application/pdf"
    if extension == "doc":
        return "application/msword"
    if extension == "docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if extension == "xls":
        return "application/vnd.ms-excel"
    if extension == "xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if extension == "ppt":
        return "application/vnd.ms-powerpoint"
    if extension == "pptx":
        return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if extension == "rtf":
        return "application/rtf"
    if extension == "py":
        return "text/x-python"
    if extension == "ipynb":
        return "application/x-ipynb+json"
    if extension == "json":
        return "application/json"
    if extension == "csv":
        return "text/csv"
    if extension == "tsv":
        return "text/tab-separated-values"
    if extension in {"yaml", "yml"}:
        return "text/yaml"
    if extension == "sql":
        return "text/x-sql"
    if extension == "css":
        return "text/css"
    if extension == "html":
        return "text/html"
    if extension in TEXT_CONTEXT_EXTENSIONS:
        return "text/plain"
    return "application/octet-stream"


def normalize_entity_id(value: object, *, field: str) -> str:
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", text):
        raise ValueError(f"invalid {field}")
    return text


def sanitize_attachment_id(value: object) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"att-[a-f0-9]{12}", text):
        raise ValueError("invalid attachment_id")
    return text


def clean_text(value: object, default: str = "") -> str:
    text = str(value if value is not None else default).strip()
    return text if text else default


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")
