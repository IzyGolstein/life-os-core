"""HTTP server for the first Life OS Core backend slice."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .agent_state import agent_run_artifacts_payload, agent_run_log_payload, agent_runs_payload, wiki_thread_payload, wiki_threads_payload
from .agent_bridge import ask_record, handle_agent_post, resolve_pilot_issue_id, send_sse
from .auth import (
    AuthError,
    apply_auth_context,
    auth_required,
    auth_status_payload,
    login_dev_user,
    tenant_from_query,
    user_from_authorization_header,
)
from .chat_state import chat_thread_payload, chat_threads_payload
from .context import preview_context
from .migration import build_manifest
from .pilot_state import load_pilot_state, prepare_agent_run, upsert_pilot_item
from .plane_assets import content_type_for, handle_upload_post, resolve_download
from .plane_adapter import handle_plane_get, handle_plane_write
from .providers import list_provider_previews, preview_provider
from .tenant_store import (
    delete_project_file_context,
    resolve_project_attachment_file,
    resolve_project_attachment_text,
    tenant_storage_status,
)
from .v1 import attachments_payload, dashboard_payload, record_detail_payload, run_records, save_review_payload


def run_server(root: Path, host: str, port: int) -> None:
    class Handler(LifeOSHandler):
        repo_root = root

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Life OS Core backend running at http://{host}:{port}")
    print(f"Repository root: {root}")
    server.serve_forever()


def multipart_header_param(headers_text: str, name: str) -> str:
    match = re.search(rf'{re.escape(name)}="([^"]*)"', headers_text, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def multipart_content_type(headers_text: str) -> str:
    match = re.search(r"content-type:\s*([^\r\n;]+)", headers_text, flags=re.IGNORECASE)
    return match.group(1).strip().lower() if match else ""


def is_plane_adapter_path(path: str) -> bool:
    return (
        path.startswith("/api/assets/")
        or path.startswith("/api/instances/")
        or path.startswith("/api/users/")
        or path.startswith("/api/workspaces/")
        or path.startswith("/auth/")
    )


def download_requires_auth(asset: dict[str, Any], file_path: Path, force_download: bool) -> bool:
    if force_download:
        return True
    return not content_type_for(asset, file_path).startswith("image/")


class LifeOSHandler(BaseHTTPRequestHandler):
    repo_root: Path

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/auth/sign-out/":
            self._send_json({"ok": True, "signed_out": True})
            return
        project_file_match = re.fullmatch(r"/api/life-os/knowledge/project-files/([^/]+)/(open|download|text)/?", parsed.path)
        if project_file_match:
            query = parse_qs(parsed.query)
            try:
                tenant_id = tenant_from_query(
                    parsed.path,
                    str((query.get("tenant_id") or [""])[0]),
                    self.headers.get("Authorization") or "",
                )
                action = project_file_match.group(2)
                if action == "text":
                    attachment, file_path = resolve_project_attachment_text(
                        self.repo_root,
                        tenant_id=tenant_id,
                        project_id=str((query.get("project_id") or [""])[0]),
                        attachment_id=project_file_match.group(1),
                    )
                    self._send_file(file_path, "text/plain; charset=utf-8", f"{attachment.get('filename') or file_path.stem}.txt", False)
                else:
                    attachment, file_path = resolve_project_attachment_file(
                        self.repo_root,
                        tenant_id=tenant_id,
                        project_id=str((query.get("project_id") or [""])[0]),
                        attachment_id=project_file_match.group(1),
                    )
                    force_download = action == "download"
                    self._send_file(file_path, str(attachment.get("content_type") or "application/octet-stream"), str(attachment.get("filename") or file_path.name), force_download)
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            return
        download = resolve_download(self.repo_root, parsed.path)
        if download:
            try:
                asset, file_path, force_download = download
                if auth_required() and download_requires_auth(asset, file_path, force_download):
                    user_from_authorization_header(self.headers.get("Authorization") or "")
                self._send_file(file_path, content_type_for(asset, file_path), asset["attributes"]["name"], force_download)
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        try:
            plane_response = handle_plane_get(
                self.repo_root,
                parsed.path,
                parse_qs(parsed.query),
                self._plane_user_context(parsed.path),
            )
            if plane_response:
                status, payload = plane_response
                self._send_json(payload, status=status)
                return
        except AuthError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        if parsed.path == "/":
            self._send_html(index_html())
            return
        if parsed.path == "/health":
            self._send_json({"ok": True, "app": "life-os-core"})
            return
        if parsed.path == "/api/life-os/auth/status":
            self._send_json(auth_status_payload())
            return
        if parsed.path == "/api/life-os/auth/me":
            try:
                user = user_from_authorization_header(self.headers.get("Authorization") or "")
                self._send_json(
                    {
                        "ok": True,
                        "user": {
                            "id": user.user_id,
                            "username": user.username,
                            "display_name": user.display_name,
                            "tenant_id": user.tenant_id,
                            "role": user.role,
                        },
                    }
                )
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        if parsed.path == "/api/life-os/storage/status":
            try:
                if auth_required():
                    user_from_authorization_header(self.headers.get("Authorization") or "")
                self._send_json(tenant_storage_status(self.repo_root))
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        if parsed.path == "/api/status":
            manifest = build_manifest(self.repo_root)
            self._send_json(
                {
                    "ok": True,
                    "app": "life-os-core",
                    "repo_root": str(self.repo_root),
                    "target_map": manifest["target_map"],
                    "migration_summary": manifest["summary"],
                    "providers": list_provider_previews(self.repo_root),
                }
            )
            return
        if parsed.path == "/api/life-os/v1/dashboard":
            self._send_json(dashboard_payload(self.repo_root))
            return
        if parsed.path == "/api/life-os/v1/runs":
            self._send_json({"ok": True, "runs": run_records(self.repo_root)})
            return
        if parsed.path == "/api/life-os/v1/attachments":
            query = parse_qs(parsed.query)
            self._send_json(
                attachments_payload(
                    self.repo_root,
                    tenant_id=str((query.get("tenant_id") or ["local-default"])[0]),
                    project_id=str((query.get("project_id") or [""])[0]),
                )
            )
            return
        record_match = re.fullmatch(r"/api/records/(.+)", parsed.path)
        if record_match:
            try:
                self._send_json(record_detail_payload(self.repo_root, unquote(record_match.group(1))))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            return
        if parsed.path == "/api/migration/manifest":
            self._send_json(build_manifest(self.repo_root))
            return
        if parsed.path == "/api/records":
            limit = int(parse_qs(parsed.query).get("limit", ["100"])[0])
            manifest = build_manifest(self.repo_root)
            items = manifest["items"]
            assert isinstance(items, list)
            self._send_json({"items": items[:limit], "total": len(items)})
            return
        if parsed.path == "/api/pilot/state":
            self._send_json(load_pilot_state(self.repo_root, scope=self._tenant_scope()))
            return
        if parsed.path == "/api/life-os/agent-runs":
            try:
                query = parse_qs(parsed.query)
                tenant_id = self._tenant_scope() or ""
                project_id = str((query.get("project_id") or [""])[0])
                issue_id = resolve_pilot_issue_id(
                    self.repo_root,
                    str((query.get("issue_id") or [""])[0]),
                    scope=tenant_id or None,
                    project_id=project_id or None,
                )
                self._send_json(
                    agent_runs_payload(
                        self.repo_root,
                        issue_id=issue_id,
                        project_id=project_id,
                        tenant_id=tenant_id,
                    )
                )
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        if parsed.path == "/api/life-os/chat/threads":
            try:
                self._send_json(chat_threads_payload(self.repo_root, tenant_id=self._tenant_scope() or ""))
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        if parsed.path == "/api/life-os/chat/thread":
            try:
                query = parse_qs(parsed.query)
                thread_id = str((query.get("thread_id") or [""])[0])
                self._send_json(chat_thread_payload(self.repo_root, thread_id, tenant_id=self._tenant_scope() or ""))
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        run_log_match = re.fullmatch(r"/api/life-os/agent-runs/([^/]+)/log", parsed.path)
        if run_log_match:
            try:
                self._send_json(agent_run_log_payload(self.repo_root, run_log_match.group(1)))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            return
        run_artifacts_match = re.fullmatch(r"/api/life-os/agent-runs/([^/]+)/artifacts", parsed.path)
        if run_artifacts_match:
            try:
                self._send_json(agent_run_artifacts_payload(self.repo_root, run_artifacts_match.group(1)))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=404)
            return
        if parsed.path == "/api/life-os/wiki-agent/thread":
            query = parse_qs(parsed.query)
            self._send_json(
                wiki_thread_payload(
                    self.repo_root,
                    str((query.get("page_id") or [""])[0]),
                    str((query.get("selected_text") or [""])[0]),
                    str((query.get("selection_anchor") or [""])[0]),
                )
            )
            return
        if parsed.path == "/api/life-os/wiki-agent/threads":
            query = parse_qs(parsed.query)
            self._send_json(wiki_threads_payload(self.repo_root, str((query.get("page_id") or [""])[0])))
            return
        self._send_json({"ok": False, "error": "not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/auth/sign-out/":
                self._send_json({"ok": True, "signed_out": True})
                return
            if self.headers.get("Content-Type", "").lower().startswith("multipart/form-data"):
                if parsed.path == "/api/life-os/knowledge/project-files/ingest":
                    multipart_payload = self._read_multipart_form_payload()
                    multipart_payload = apply_auth_context(
                        parsed.path,
                        multipart_payload,
                        self.headers.get("Authorization") or "",
                    )
                    agent_response = handle_agent_post(self.repo_root, parsed.path, multipart_payload)
                    if agent_response:
                        status, response_payload = agent_response
                        self._send_json(response_payload, status=status)
                        return
                file_bytes = self._read_multipart_file()
                upload_response = handle_upload_post(self.repo_root, parsed.path, file_bytes)
                if upload_response:
                    status, response_payload = upload_response
                    self._send_json(response_payload, status=status)
                    return
                self._send_json({"ok": False, "error": "not found"}, status=404)
                return
            payload = self._read_json()
            if parsed.path == "/api/life-os/auth/login":
                self._send_json(login_dev_user(payload))
                return
            payload = apply_auth_context(parsed.path, payload, self.headers.get("Authorization") or "")
            if parsed.path == "/api/ask-record-stream":
                send_sse(self, ask_record(self.repo_root, payload))
                return
            agent_response = handle_agent_post(self.repo_root, parsed.path, payload)
            if agent_response:
                status, response_payload = agent_response
                self._send_json(response_payload, status=status)
                return
            plane_response = handle_plane_write(self.repo_root, "POST", parsed.path, payload, self._plane_user_context(parsed.path))
            if plane_response:
                status, response_payload = plane_response
                self._send_json(response_payload, status=status)
                return
            if parsed.path == "/api/context/preview":
                query = str(payload.get("query") or "")
                profile = payload.get("profile")
                preview = preview_context(self.repo_root, query, str(profile) if profile else None)
                self._send_json(asdict(preview))
                return
            if parsed.path == "/api/providers/preview":
                provider = str(payload.get("provider") or "")
                task_path = payload.get("task_path")
                preview = preview_provider(provider, self.repo_root, str(task_path) if task_path else None)
                self._send_json(asdict(preview))
                return
            if parsed.path == "/api/life-os/reviews":
                self._send_json(save_review_payload(self.repo_root, payload))
                return
            if parsed.path == "/api/pilot/work-items/upsert":
                self._send_json(upsert_pilot_item(self.repo_root, "workItems", payload.get("item") or payload, scope=self._tenant_scope()))
                return
            if parsed.path == "/api/pilot/wiki-pages/upsert":
                self._send_json(upsert_pilot_item(self.repo_root, "wikiPages", payload.get("item") or payload, scope=self._tenant_scope()))
                return
            if parsed.path == "/api/pilot/agent-runs/upsert":
                self._send_json(upsert_pilot_item(self.repo_root, "agentRuns", payload.get("item") or payload, scope=self._tenant_scope()))
                return
            if parsed.path == "/api/pilot/agent-runs/prepare":
                self._send_json(prepare_agent_run(self.repo_root, str(payload.get("workItemId") or ""), scope=self._tenant_scope()))
                return
            self._send_json({"ok": False, "error": "not found"}, status=404)
        except AuthError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)

    def do_PATCH(self) -> None:
        self._handle_plane_mutation("PATCH")

    def do_PUT(self) -> None:
        self._handle_plane_mutation("PUT")

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        project_file_match = re.fullmatch(r"/api/life-os/knowledge/project-files/([^/]+)/?", parsed.path)
        if project_file_match:
            try:
                query = parse_qs(parsed.query)
                payload = self._read_json()
                payload.setdefault("tenant_id", str((query.get("tenant_id") or [""])[0]))
                payload.setdefault("project_id", str((query.get("project_id") or [""])[0]))
                payload["attachment_id"] = project_file_match.group(1)
                payload = apply_auth_context(
                    "/api/life-os/knowledge/project-files/ingest",
                    payload,
                    self.headers.get("Authorization") or "",
                )
                self._send_json(delete_project_file_context(self.repo_root, payload))
            except AuthError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._handle_plane_mutation("DELETE")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _handle_plane_mutation(self, method: str) -> None:
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
            plane_response = handle_plane_write(self.repo_root, method, parsed.path, payload, self._plane_user_context(parsed.path))
            if plane_response:
                status, response_payload = plane_response
                self._send_json(response_payload, status=status)
                return
            self._send_json({"ok": False, "error": "not found"}, status=404)
        except AuthError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=exc.status)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)

    def _plane_user_context(self, path: str) -> Any:
        if not is_plane_adapter_path(path):
            return None
        authorization_header = self.headers.get("Authorization") or ""
        if not authorization_header and not auth_required():
            return None
        return user_from_authorization_header(authorization_header)

    def _tenant_scope(self) -> str | None:
        authorization_header = self.headers.get("Authorization") or ""
        if not authorization_header and not auth_required():
            return None
        return user_from_authorization_header(authorization_header).tenant_id

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length") or "0"
        length = int(raw_length)
        if length == 0:
            return {}
        if length > 512_000:
            raise ValueError("payload too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _read_multipart_file(self) -> bytes:
        payload = self._read_multipart_form_payload()
        file_bytes = payload.get("file_bytes")
        if not isinstance(file_bytes, bytes):
            raise ValueError("missing file field")
        return file_bytes

    def _read_multipart_form_payload(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length") or "0"
        length = int(raw_length)
        if length == 0:
            raise ValueError("empty upload")
        if length > 20_000_000:
            raise ValueError("payload too large")
        content_type = self.headers.get("Content-Type") or ""
        boundary_match = None
        for part in content_type.split(";"):
            key, _, value = part.strip().partition("=")
            if key.lower() == "boundary":
                boundary_match = value.strip().strip('"')
                break
        if not boundary_match:
            raise ValueError("missing multipart boundary")
        body = self.rfile.read(length)
        boundary = f"--{boundary_match}".encode("utf-8")
        payload: dict[str, Any] = {}
        for raw_part in body.split(boundary):
            part = raw_part.strip(b"\r\n")
            if not part or part == b"--" or b"\r\n\r\n" not in part:
                continue
            header_blob, content = part.split(b"\r\n\r\n", 1)
            headers_text = header_blob.decode("utf-8", errors="replace")
            field_name = multipart_header_param(headers_text, "name")
            if not field_name:
                continue
            if content.endswith(b"\r\n"):
                content = content[:-2]
            if content.endswith(b"--"):
                content = content[:-2]
            if field_name == "file":
                payload["file_bytes"] = content
                filename = multipart_header_param(headers_text, "filename")
                if filename:
                    payload["filename"] = filename
                content_type = multipart_content_type(headers_text)
                if content_type:
                    payload["content_type"] = content_type
                continue
            payload[field_name] = content.decode("utf-8", errors="replace")
        if "file_bytes" not in payload:
            raise ValueError("missing file field")
        return payload

    def _send_json(self, payload: object, status: int = 200) -> None:
        if status == 204:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str, filename: str, force_download: bool) -> None:
        body = path.read_bytes()
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        disposition = "attachment" if force_download else "inline"
        safe_filename = filename.replace('"', "")
        self.send_header("Content-Disposition", f'{disposition}; filename="{safe_filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Credentials", "false")


def index_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Life OS Core</title>
  <style>
    :root { color-scheme: light; }
    body { font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #f5f5f2; color: #1f2328; }
    main { max-width: 1120px; margin: 0 auto; padding: 28px 20px 44px; }
    header { display: flex; align-items: flex-start; justify-content: space-between; gap: 20px; margin-bottom: 22px; }
    h1 { font-size: 26px; margin: 0 0 7px; letter-spacing: 0; }
    h2 { font-size: 15px; margin: 0 0 12px; }
    p { color: #5b6269; max-width: 760px; margin: 0; line-height: 1.45; }
    button { border: 1px solid #24292f; background: #24292f; color: #fff; border-radius: 6px; padding: 8px 11px; cursor: pointer; font: inherit; }
    input { width: min(680px, 100%); border: 1px solid #c9c7bf; border-radius: 6px; padding: 9px 10px; font: inherit; box-sizing: border-box; }
    .muted { color: #6b7178; }
    .pill { display: inline-flex; align-items: center; border: 1px solid #d2d0c7; border-radius: 999px; padding: 5px 9px; background: #fff; font-size: 13px; color: #4c535a; white-space: nowrap; }
    .grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 12px; }
    .panel { border: 1px solid #d9d7cf; background: #fff; border-radius: 8px; padding: 15px; min-width: 0; }
    .wide { grid-column: span 8; }
    .side { grid-column: span 4; }
    .full { grid-column: 1 / -1; }
    .stats { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; }
    .stat { border: 1px solid #e0ded6; border-radius: 8px; padding: 12px; background: #fbfbf9; }
    .stat b { display: block; font-size: 24px; margin-bottom: 2px; }
    .stat span { color: #626970; font-size: 12px; }
    .provider { display: flex; justify-content: space-between; gap: 10px; padding: 10px 0; border-top: 1px solid #ededE8; }
    .provider:first-child { border-top: 0; padding-top: 0; }
    .ok { color: #137333; font-weight: 650; }
    .warn { color: #9a5b00; font-weight: 650; }
    .list { display: grid; gap: 8px; }
    .row { border: 1px solid #e3e1da; border-radius: 7px; padding: 10px; background: #fbfbf9; }
    .row strong { display: block; font-size: 14px; margin-bottom: 3px; overflow-wrap: anywhere; }
    .row small { color: #666d75; overflow-wrap: anywhere; }
    .actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 12px; }
    details { margin-top: 10px; }
    pre { background: #f0efea; border-radius: 7px; padding: 12px; overflow: auto; max-height: 340px; }
    @media (max-width: 820px) {
      header { display: block; }
      .wide, .side { grid-column: 1 / -1; }
      .stats { grid-template-columns: repeat(2, 1fr); }
    }
  </style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>Life OS Core</h1>
      <p>Clean Markdown core backend. This screen is for reviewing migration, context selection, and provider readiness before Plane is connected.</p>
    </div>
    <span class="pill" id="health">Loading</span>
  </header>
  <div class="grid">
    <section class="panel wide">
      <h2>Migration Review</h2>
      <div class="stats" id="stats"></div>
      <p class="muted" style="margin-top: 12px;">No files are moved yet. The manifest is a review artifact for deciding what becomes active brain, archive, vendor reference, or generated cache.</p>
    </section>
    <section class="panel side">
      <h2>Provider Readiness</h2>
      <div id="providers"></div>
    </section>
    <section class="panel full">
      <h2>Context Preview</h2>
      <input id="query" value="Запусти Codex по backend repo для Life OS" />
      <div class="actions">
        <button onclick="previewContext()">Preview context</button>
        <span class="muted" id="contextProfile"></span>
      </div>
      <div class="grid" style="margin-top: 12px;">
        <div class="panel wide">
          <h2>Included</h2>
          <div class="list" id="included"></div>
        </div>
        <div class="panel side">
          <h2>Excluded By Default</h2>
          <div class="list" id="excluded"></div>
        </div>
      </div>
    </section>
    <section class="panel full">
      <h2>Next Slice</h2>
      <p>Create a clean <code>life-os-brain</code> skeleton and copy only reviewed active core from the manifest. Plane integration should start with one mirrored project and one work item, not a broad migration.</p>
      <details>
        <summary>Raw status JSON</summary>
        <pre id="rawStatus"></pre>
      </details>
    </section>
  </div>
  <script>
    async function loadStatus() {
      const status = await fetch('/api/status').then(r => r.json());
      document.getElementById('health').textContent = status.ok ? 'Backend ready' : 'Backend error';
      document.getElementById('rawStatus').textContent = JSON.stringify(status, null, 2);
      renderStats(status.migration_summary || {});
      renderProviders(status.providers || []);
    }
    function renderStats(summary) {
      const order = ['active', 'archive', 'generated_rebuild', 'vendor', 'omit_or_external_repo'];
      const labels = {
        active: 'Active candidates',
        archive: 'Archive',
        generated_rebuild: 'Rebuild',
        vendor: 'Vendor refs',
        omit_or_external_repo: 'External/omit'
      };
      document.getElementById('stats').innerHTML = order.map(key =>
        `<div class="stat"><b>${summary[key] || 0}</b><span>${labels[key]}</span></div>`
      ).join('');
    }
    function renderProviders(providers) {
      document.getElementById('providers').innerHTML = providers.map(provider => `
        <div class="provider">
          <div>
            <strong>${provider.provider}</strong><br />
            <small class="muted">${provider.executable || provider.setup_hint || 'not configured'}</small>
          </div>
          <span class="${provider.installed ? 'ok' : 'warn'}">${provider.installed ? 'ready' : 'missing'}</span>
        </div>
      `).join('');
    }
    async function previewContext() {
      const preview = await fetch('/api/context/preview', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({query: document.getElementById('query').value})
      }).then(r => r.json());
      document.getElementById('contextProfile').textContent = `profile: ${preview.profile}`;
      document.getElementById('included').innerHTML = (preview.included || []).map(item => `
        <div class="row">
          <strong>${item.title || item.new_path}</strong>
          <small>${item.new_path}<br />from ${item.old_path}</small>
        </div>
      `).join('') || '<p class="muted">No context selected.</p>';
      document.getElementById('excluded').innerHTML = (preview.excluded || []).map(item => `
        <div class="row">
          <strong>${item.path}</strong>
          <small>${item.reason}</small>
        </div>
      `).join('');
    }
    loadStatus();
    previewContext();
  </script>
</main>
</body>
</html>"""
