from __future__ import annotations

import io
import os
import json
import subprocess
import threading
import unittest
import zipfile
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from life_os_core.context import preview_context
from life_os_core.migration import route_record
from life_os_core.markdown_store import MarkdownRecord
from life_os_core.plane_assets import (
    AGENT_USER_ID,
    asset_file_path,
    asset_exists,
    comments_as_history,
    execute_issue_agent_run,
    handle_asset_get,
    handle_asset_write,
    handle_upload_post,
    list_issue_attachments,
    resolve_download,
    build_issue_agent_prompt,
)
from life_os_core.feedback_flow import load_feedback_candidates
from life_os_core.pilot_state import load_pilot_state, prepare_agent_run, upsert_pilot_item
from life_os_core.agent_bridge import codex_timeout_seconds, handle_agent_post, resolve_pilot_issue_id, run_codex_cli_prompt
from life_os_core.chat_state import chat_thread_payload, chat_threads_payload
from life_os_core.agent_state import (
    agent_run_artifacts_payload,
    agent_run_log_payload,
    agent_runs_payload,
    create_issue_agent_plan,
    load_agent_state,
    save_agent_state,
    wiki_thread_payload,
    wiki_threads_payload,
)
from life_os_core.auth import AuthError, AuthUser, apply_auth_context, login_dev_user, user_from_authorization_header
from life_os_core.plane_adapter import handle_plane_get, handle_plane_write
from life_os_core.server import download_requires_auth
from life_os_core.providers import normalize_provider, preview_provider
from life_os_core.tenant_store import (
    delete_project_file_context,
    load_tenant_state,
    resolve_project_attachment_file,
    resolve_project_attachment_text,
    save_tenant_state,
    tenant_storage_status,
)
from life_os_core.v1 import dashboard_payload, record_detail_payload, save_review_payload


ROOT = Path(os.environ.get("LIFE_OS_TEST_ROOT", APP_ROOT)).resolve()


def simple_pdf_bytes(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET"
    return f"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj
4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj
5 0 obj << /Length {len(stream)} >> stream
{stream}
endstream endobj
trailer << /Root 1 0 R >>
%%EOF
""".encode("latin-1")


def simple_docx_bytes(text: str) -> bytes:
    xml_text = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    document = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body><w:p><w:r><w:t>{xml_text}</w:t></w:r></w:p></w:body>
</w:document>"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "")
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


class MigrationRoutingTest(unittest.TestCase):
    def test_old_ui_is_archived(self) -> None:
        record = MarkdownRecord(
            path="prototypes/life-os-ui-playground/index.html.md",
            id=None,
            type=None,
            status=None,
            privacy=None,
            project=None,
            role=None,
            updated=None,
            title=None,
            frontmatter={},
        )
        item = route_record(record)
        self.assertEqual(item.disposition, "archive")
        self.assertIn("99_archive/old-ui/", item.new_path or "")

    def test_profile_routes_to_me(self) -> None:
        record = MarkdownRecord(
            path="profile.md",
            id="profile",
            type="profile",
            status="active",
            privacy="sensitive",
            project=None,
            role=None,
            updated="2026-06-03",
            title="Profile",
            frontmatter={},
        )
        item = route_record(record)
        self.assertEqual(item.new_path, "00_me/profile.md")
        self.assertEqual(item.disposition, "active")


class ProviderPreviewTest(unittest.TestCase):
    def test_provider_aliases(self) -> None:
        self.assertEqual(normalize_provider("codex"), "codex_cli")
        self.assertEqual(normalize_provider("claude"), "claude_code")

    def test_unknown_provider_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            preview_provider("random-agent", ROOT)

    def test_provider_preview_uses_host_runner_status_when_configured(self) -> None:
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "ok": True,
                        "providers": {
                            "codex_cli": {
                                "installed": True,
                                "executable": "/Applications/Codex.app/Contents/Resources/codex",
                            }
                        },
                    }
                ).encode("utf-8")

        with (
            patch.dict(os.environ, {"LIFE_OS_PROVIDER_RUNNER_URL": "http://host.docker.internal:8790"}, clear=False),
            patch("life_os_core.providers.urllib.request.urlopen", return_value=FakeResponse()),
            patch("life_os_core.providers.shutil.which", return_value=None),
        ):
            preview = preview_provider("codex_cli", ROOT)

        self.assertTrue(preview.installed)
        self.assertEqual(preview.executable, "/Applications/Codex.app/Contents/Resources/codex")
        self.assertEqual(preview.launch_mode, "host_provider_runner")

    def test_codex_runner_url_delegates_to_host_runner(self) -> None:
        requests = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "response": "host runner result",
                            "run_path": "projects/life-os/runs/result.md",
                            "log_path": "projects/life-os/runs/result.transcript.txt",
                        },
                    }
                ).encode("utf-8")

        def fake_urlopen(request, timeout):
            requests.append((request, timeout))
            return FakeResponse()

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "LIFE_OS_PROVIDER_RUNNER_URL": "http://host.docker.internal:8790",
                    "LIFE_OS_PROVIDER_RUNNER_REPO_ROOT": "/host/life-os-1",
                },
                clear=False,
            ),
            patch("life_os_core.agent_bridge.urllib.request.urlopen", side_effect=fake_urlopen),
            patch("life_os_core.agent_bridge.shutil.which", side_effect=AssertionError("container must not execute Codex directly")),
        ):
            root = Path(tmp)
            result = run_codex_cli_prompt(root, "wiki-selection", "Answer with context.", sandbox="workspace-write")

        payload = json.loads(requests[0][0].data.decode("utf-8"))
        self.assertEqual(result["response"], "host runner result")
        self.assertEqual(payload["repo_root"], "/host/life-os-1")
        self.assertEqual(payload["surface"], "wiki-selection")
        self.assertEqual(payload["sandbox"], "workspace-write")
        self.assertEqual(payload["prompt"], "Answer with context.")


class ContextPreviewTest(unittest.TestCase):
    def test_execution_query_uses_execution_profile(self) -> None:
        preview = preview_context(ROOT, "Запусти codex по backend repo", limit=3)
        self.assertEqual(preview.profile, "execution")
        self.assertTrue(preview.included)

    def test_feedback_skillopt_query_uses_execution_profile(self) -> None:
        preview = preview_context(ROOT, "SkillLens SkillOpt feedback candidate flow", limit=5)
        self.assertEqual(preview.profile, "execution")
        self.assertTrue(preview.included)
        self.assertFalse(any(str(item.get("new_path") or "").startswith("02_knowledge/notes/") for item in preview.included))

    def test_context_preview_exposes_wiki_role_and_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "answers/cases/example").mkdir(parents=True)
            (root / "answers/cases/example/answer.md").write_text(
                """---
id: example_answer
type: answer
status: active
privacy: sensitive
updated: 2026-06-14
source_ids:
  - source_one
derived_from:
  - inbox/raw.md
---

# Example Answer

Life OS agent pipeline proof.
""",
                encoding="utf-8",
            )

            preview = preview_context(root, "agent pipeline proof research", profile="research", limit=5)

        self.assertEqual(preview.profile, "research")
        self.assertTrue(preview.included)
        included = preview.included[0]
        self.assertEqual(included["wiki_role"], "compiled")
        self.assertEqual(included["source_ids"], ["source_one"])
        self.assertEqual(included["derived_from"], ["inbox/raw.md"])


class V1DashboardTest(unittest.TestCase):
    def test_dashboard_record_detail_and_review_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "projects/life-os/tickets").mkdir(parents=True)
            (root / "projects/life-os/runs").mkdir(parents=True)
            ticket = root / "projects/life-os/tickets/2026-06-14-test-ticket.md"
            ticket.write_text(
                """---
id: life_os_test_ticket
type: task
status: active
privacy: sensitive
updated: 2026-06-14
role: codex_ticket
project: life_os
---

# Test Ticket

## Goal

Prove the v1 dashboard can show tasks.
""",
                encoding="utf-8",
            )
            (root / "projects/life-os/runs/2026-06-14-test-run.md").write_text(
                """---
id: test_run
type: answer
status: active
privacy: sensitive
updated: 2026-06-14
role: run_result
execution_provider: codex_cli
---

# Test Run

Done.
""",
                encoding="utf-8",
            )

            dashboard = dashboard_payload(root)
            detail = record_detail_payload(root, "life_os_test_ticket")
            review = save_review_payload(
                root,
                {
                    "title": "V1 dashboard review",
                    "outcome": "accepted",
                    "note": "The task, run, and review are connected.",
                    "source_path": "projects/life-os/tickets/2026-06-14-test-ticket.md",
                    "run_id": "test_run",
                },
            )

        self.assertTrue(dashboard["ok"])
        self.assertEqual(dashboard["summary"]["tasks"], 1)
        self.assertEqual(dashboard["summary"]["runs"], 1)
        self.assertEqual(detail["record"]["wiki_role"], "compiled")
        self.assertIn("# Test Ticket", detail["markdown"])
        self.assertTrue(review["review_path"].startswith("projects/life-os/runs/"))
        self.assertEqual(review["outcome"], "accepted")


class ChatBridgeTest(unittest.TestCase):
    def test_chat_message_runs_codex_and_persists_prompt_packet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / ".agents/skills/coding-feature-implementation"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Coding Feature Implementation\n", encoding="utf-8")
            (root / "projects/life-os/runs").mkdir(parents=True)

            def fake_run(root_arg, surface, prompt, **kwargs):
                self.assertEqual(root_arg, root)
                self.assertEqual(surface, "chat")
                self.assertIn("Life OS Agent in the general chat surface", prompt)
                self.assertIn("coding-feature-implementation", prompt)
                return {
                    "response": "Codex answer from Life OS chat.",
                    "run_path": "projects/life-os/runs/chat.md",
                    "log_path": "projects/life-os/runs/chat.transcript.txt",
                }

            with patch("life_os_core.agent_bridge.run_codex_cli_prompt", side_effect=fake_run):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/chat/message",
                    {
                        "prompt": "Implement a tiny backend fix",
                        "tenant_id": "tenant-alex",
                        "user_id": "alex",
                        "provider": "codex_cli",
                    },
                )
            packet_path = root / response["prompt_packet_path"]
            packet = json.loads(packet_path.read_text(encoding="utf-8"))
            thread_payload = chat_thread_payload(root, response["thread"]["id"], tenant_id="tenant-alex")
            threads_payload = chat_threads_payload(root, tenant_id="tenant-alex")

        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(response["response"], "Codex answer from Life OS chat.")
        self.assertEqual(response["run"]["status"], "completed")
        self.assertEqual(response["run"]["provider"], "codex_cli")
        self.assertEqual(packet["surface"], "general_chat")
        self.assertEqual(packet["intent"], "repo_change_or_technical_task")
        self.assertTrue(any(skill["id"] == "coding-feature-implementation" for skill in packet["selected_skills"]))
        self.assertEqual(thread_payload["thread"]["id"], response["thread"]["id"])
        self.assertEqual(len(thread_payload["thread"]["messages"]), 2)
        self.assertEqual(thread_payload["thread"]["messages"][0]["role"], "user")
        self.assertEqual(thread_payload["thread"]["messages"][-1]["role"], "assistant")
        self.assertEqual(thread_payload["thread"]["messages"][-1]["text"], "Codex answer from Life OS chat.")
        self.assertEqual(threads_payload["threads"][0]["tenantId"], "tenant-alex")
        self.assertEqual(threads_payload["threads"][0]["messageCount"], 2)
        self.assertEqual(threads_payload["threads"][0]["lastMessage"], "Codex answer from Life OS chat.")

    def test_chat_message_accepts_auth_scoped_payload(self) -> None:
        env = {
            "LIFE_OS_DEV_PASSWORD": "1204",
            "LIFE_OS_SESSION_SECRET": "test-session-secret",
            "LIFE_OS_AUTH_REQUIRED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=False):
            root = Path(tmp)
            login = login_dev_user({"username": "alex", "password": "1204"})
            scoped = apply_auth_context(
                "/api/life-os/chat/message",
                {"prompt": "Short question", "provider": "codex_cli"},
                f"Bearer {login['access_token']}",
            )

            with patch("life_os_core.agent_bridge.run_codex_cli_prompt", return_value={"response": "ok", "run_path": "", "log_path": ""}):
                status, response = handle_agent_post(root, "/api/life-os/chat/message", scoped)

        self.assertEqual(status, 200)
        self.assertEqual(response["thread"]["tenantId"], "tenant-alex")
        self.assertEqual(response["thread"]["userId"], "alex")

    def test_chat_start_accepts_auth_scoped_payload(self) -> None:
        env = {
            "LIFE_OS_DEV_PASSWORD": "1204",
            "LIFE_OS_SESSION_SECRET": "test-session-secret",
            "LIFE_OS_AUTH_REQUIRED": "1",
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env, clear=False):
            root = Path(tmp)
            login = login_dev_user({"username": "pauline", "password": "1204"})
            scoped = apply_auth_context(
                "/api/life-os/chat/start",
                {"prompt": "Short question", "provider": "codex_cli", "execute_provider": False},
                f"Bearer {login['access_token']}",
            )

            status, response = handle_agent_post(root, "/api/life-os/chat/start", scoped)
            threads_payload = chat_threads_payload(root, tenant_id="tenant-pauline")

        self.assertEqual(status, 200)
        self.assertEqual(response["thread"]["tenantId"], "tenant-pauline")
        self.assertEqual(response["thread"]["userId"], "pauline")
        self.assertEqual(threads_payload["threads"][0]["id"], response["thread"]["id"])

    def test_chat_start_persists_running_thread_before_provider_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "projects/life-os/runs").mkdir(parents=True)
            provider_started = threading.Event()
            provider_can_finish = threading.Event()

            def fake_run(root_arg, surface, prompt, **kwargs):
                provider_started.set()
                self.assertTrue(provider_can_finish.wait(timeout=2))
                kwargs["event_callback"]({"event": "exec_command", "message": "Ran smoke command.", "phase": "command"})
                return {
                    "response": "Async Codex answer.",
                    "run_path": "projects/life-os/runs/chat.md",
                    "log_path": "projects/life-os/runs/chat.transcript.txt",
                }

            with patch("life_os_core.agent_bridge.run_codex_cli_prompt", side_effect=fake_run):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/chat/start",
                    {
                        "prompt": "Question that should persist immediately",
                        "tenant_id": "tenant-alex",
                        "user_id": "alex",
                        "provider": "codex_cli",
                    },
                )
                threads_payload = chat_threads_payload(root, tenant_id="tenant-alex")
                thread_payload = chat_thread_payload(root, response["thread"]["id"], tenant_id="tenant-alex")

                self.assertEqual(status, 202)
                self.assertTrue(response["ok"])
                self.assertEqual(response["run"]["status"], "running")
                self.assertEqual(response["response"], "")
                self.assertTrue(threads_payload["threads"])
                self.assertEqual(threads_payload["threads"][0]["id"], response["thread"]["id"])
                self.assertEqual(threads_payload["threads"][0]["messageCount"], 1)
                self.assertEqual(threads_payload["threads"][0]["latestRunStatus"], "running")
                self.assertEqual(thread_payload["thread"]["messages"][0]["role"], "user")

                self.assertTrue(provider_started.wait(timeout=1))
                provider_can_finish.set()

                for _ in range(20):
                    thread_payload = chat_thread_payload(root, response["thread"]["id"], tenant_id="tenant-alex")
                    if thread_payload["runs"][0]["status"] == "completed":
                        break
                    provider_can_finish.wait(timeout=0.05)

            self.assertEqual(thread_payload["runs"][0]["status"], "completed")
            self.assertTrue(any(event["event"] == "exec_command" for event in thread_payload["runs"][0]["events"]))
            self.assertEqual(thread_payload["thread"]["messages"][-1]["text"], "Async Codex answer.")


class GitBridgeTest(unittest.TestCase):
    def test_git_commit_requires_confirm_and_uses_allowlisted_repo(self) -> None:
        from life_os_core.git_bridge import git_commit_payload, git_status_payload

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True, text=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True, text=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=root, check=True, capture_output=True, text=True)
            (root / "note.md").write_text("hello\n", encoding="utf-8")

            status = git_status_payload(root, {"repo_id": "life-os"})
            alias_status = git_status_payload(root, {"repo": "life-os"})
            with self.assertRaises(ValueError):
                git_commit_payload(root, {"repo_id": "life-os", "message": "Add note"})
            committed = git_commit_payload(root, {"repo_id": "life-os", "message": "Add note", "confirm": True})

        self.assertTrue(status["status"].strip())
        self.assertEqual(alias_status["repo_id"], "life-os")
        self.assertTrue(committed["commit"])
        self.assertFalse(committed["after"]["status"].strip())

    def test_git_bridge_rejects_unknown_repo(self) -> None:
        from life_os_core.git_bridge import git_status_payload

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                git_status_payload(Path(tmp), {"repo_id": "../outside"})


class TenantKnowledgeStoreTest(unittest.TestCase):
    def test_dev_auth_seeds_alex_and_pauline_and_binds_tenant_context(self) -> None:
        env = {
            "LIFE_OS_DEV_PASSWORD": "1204",
            "LIFE_OS_SESSION_SECRET": "test-session-secret",
            "LIFE_OS_AUTH_REQUIRED": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            alex_login = login_dev_user({"username": "Alex", "password": "1204"})
            pauline_login = login_dev_user({"username": "pauline", "password": "1204"})
            alex = user_from_authorization_header(f"Bearer {alex_login['access_token']}")
            pauline = user_from_authorization_header(f"Bearer {pauline_login['access_token']}")
            scoped = apply_auth_context(
                "/api/life-os/knowledge/context-preview",
                {"project_id": "life-os"},
                f"Bearer {alex_login['access_token']}",
            )

        self.assertEqual(alex.tenant_id, "tenant-alex")
        self.assertEqual(pauline.tenant_id, "tenant-pauline")
        self.assertEqual(scoped["tenant_id"], "tenant-alex")
        self.assertEqual(scoped["user_id"], "alex")

    def test_dev_auth_rejects_cross_tenant_payload(self) -> None:
        env = {
            "LIFE_OS_DEV_PASSWORD": "1204",
            "LIFE_OS_SESSION_SECRET": "test-session-secret",
            "LIFE_OS_AUTH_REQUIRED": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            alex_login = login_dev_user({"username": "alex", "password": "1204"})
            with self.assertRaises(AuthError) as ctx:
                apply_auth_context(
                    "/api/life-os/knowledge/context-preview",
                    {"tenant_id": "tenant-pauline", "project_id": "life-os"},
                    f"Bearer {alex_login['access_token']}",
                )

        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("tenant mismatch", str(ctx.exception))

    def test_tenant_storage_status_is_portable_and_reports_disk_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-alex",
                    "user_id": "alex",
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "tenant-alex",
                    "project_id": "life-os",
                    "filename": "context.md",
                    "content_type": "text/markdown",
                    "text": "portable storage marker",
                },
            )
            status = tenant_storage_status(root)

        self.assertEqual(status["backend"], "filesystem-json")
        self.assertIn("tenant-alex", status["tenant_ids"])
        self.assertGreater(status["file_count"], 0)
        self.assertGreater(status["total_bytes"], 0)

    def test_plane_mirror_state_is_scoped_by_authenticated_tenant(self) -> None:
        alex = AuthUser(user_id="alex", username="alex", display_name="Alex", tenant_id="tenant-alex")
        pauline = AuthUser(user_id="pauline", username="pauline", display_name="Pauline", tenant_id="tenant-pauline")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Alex private project", "identifier": "AX"},
                alex,
            )
            _, alex_projects = handle_plane_get(root, "/api/workspaces/life-os/projects/", {}, alex)
            _, pauline_projects = handle_plane_get(root, "/api/workspaces/life-os/projects/", {}, pauline)

        self.assertTrue(any(project["name"] == "Alex private project" for project in alex_projects))
        self.assertFalse(any(project["name"] == "Alex private project" for project in pauline_projects))

    def test_plane_user_payload_uses_authenticated_user(self) -> None:
        pauline = AuthUser(user_id="pauline", username="pauline", display_name="Pauline", tenant_id="tenant-pauline")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, me = handle_plane_get(root, "/api/users/me/", {}, pauline)
            _, settings = handle_plane_get(root, "/api/users/me/settings/", {}, pauline)
            _, members = handle_plane_get(root, "/api/workspaces/life-os/members/", {}, pauline)

        self.assertEqual(me["id"], "pauline")
        self.assertEqual(me["display_name"], "Pauline")
        self.assertEqual(me["email"], "pauline@life-os.local")
        self.assertEqual(settings["email"], "pauline@life-os.local")
        self.assertTrue(any(member["display_name"] == "Pauline" for member in members))
        self.assertFalse(any(member.get("display_name") == "Alex" for member in members))

    def test_tenant_bootstrap_and_project_file_context_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alex",
                    "profile": {"display_name": "Alex", "summary": "Alex likes AI economics."},
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-b",
                    "user_id": "other",
                    "profile": {"display_name": "Other", "summary": "Other likes private finance."},
                    "project": {"id": "life-os", "title": "Other Life OS"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "tenant-a",
                    "project_id": "life-os",
                    "filename": "alex-context.md",
                    "content_type": "text/markdown",
                    "text": "Alex-only project context: Plane second brain production.",
                    "source": {"surface": "wiki", "page_id": "WIKI-A"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "tenant-b",
                    "project_id": "life-os",
                    "filename": "other-context.md",
                    "content_type": "text/markdown",
                    "text": "Other-only private context.",
                    "source": {"surface": "wiki", "page_id": "WIKI-B"},
                },
            )
            status, preview = handle_agent_post(
                root,
                "/api/life-os/knowledge/context-preview",
                {"tenant_id": "tenant-a", "project_id": "life-os"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(preview["tenant_id"], "tenant-a")
        self.assertEqual(preview["project"]["id"], "life-os")
        rendered = json.dumps(preview, ensure_ascii=False)
        self.assertIn("Alex-only project context", rendered)
        self.assertNotIn("Other-only private context", rendered)

    def test_project_file_ingest_requires_project_in_same_tenant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alex",
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            with self.assertRaises(ValueError):
                handle_agent_post(
                    root,
                    "/api/life-os/knowledge/project-files/ingest",
                    {
                        "tenant_id": "tenant-b",
                        "project_id": "life-os",
                        "filename": "leak.md",
                        "content_type": "text/markdown",
                        "text": "Should not attach across tenants.",
                    },
                )

    def test_project_file_ingest_rejects_unsafe_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alex",
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            unsafe_payload = {
                "tenant_id": "tenant-a",
                "project_id": "life-os",
                "filename": "context.md",
                "content_type": "text/markdown",
                "text": "Allowed text.",
            }
            for override in [
                {"tenant_id": "../tenant-a"},
                {"filename": "run.sh"},
                {"filename": "context.unknown", "content_type": "application/javascript"},
            ]:
                with self.subTest(override=override):
                    with self.assertRaises(ValueError):
                        handle_agent_post(
                            root,
                            "/api/life-os/knowledge/project-files/ingest",
                            {**unsafe_payload, **override},
                        )

    def test_project_file_ingest_normalizes_browser_mime_by_safe_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alex",
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "tenant-a",
                    "project_id": "life-os",
                    "filename": "analysis.py",
                    "content_type": "text/javascript",
                    "file_bytes": b"PY_MIME_MARKER = True\n",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(response["attachment"]["content_type"], "text/x-python")
        self.assertEqual(response["attachment"]["extraction_status"], "extracted")
        self.assertIn("PY_MIME_MARKER", response["attachment"]["text_preview"])

    def test_tenant_project_context_persists_across_store_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "tenant-a",
                    "user_id": "alex",
                    "profile": {"summary": "Persistent Alex profile."},
                    "project": {"id": "life-os", "title": "Life OS"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "tenant-a",
                    "project_id": "life-os",
                    "filename": "persistent-context.md",
                    "content_type": "text/markdown",
                    "text": "PERSISTENT_CONTEXT_MARKER: survives backend restart.",
                },
            )
            reloaded = load_tenant_state(root, "tenant-a")
            status, preview = handle_agent_post(
                root,
                "/api/life-os/knowledge/context-preview",
                {"tenant_id": "tenant-a", "project_id": "life-os"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(reloaded["tenant"]["id"], "tenant-a")
        self.assertIn("persistent-context.md", json.dumps(preview, ensure_ascii=False))
        self.assertIn("PERSISTENT_CONTEXT_MARKER", json.dumps(preview, ensure_ascii=False))

    def test_project_file_context_accepts_code_and_pdf_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "local-default",
                    "user_id": "alex",
                    "project": {"id": "life-os-plane", "title": "Life OS Plane"},
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "filename": "analysis.py",
                    "content_type": "application/octet-stream",
                    "file_bytes": b"PROJECT_CODE_MARKER = 'available to agents'\n",
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "filename": "paper.pdf",
                    "content_type": "application/octet-stream",
                    "file_bytes": simple_pdf_bytes("PDF_CONTEXT_MARKER: extracted from project paper."),
                },
            )
            handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "filename": "brief.docx",
                    "content_type": "application/octet-stream",
                    "file_bytes": simple_docx_bytes("DOCX_CONTEXT_MARKER: extracted from project brief."),
                },
            )
            state = load_tenant_state(root, "local-default")
            for attachment in state["attachments"].values():
                if attachment.get("filename") == "paper.pdf":
                    attachment["extraction_status"] = "pending_extraction"
                    attachment["extracted_text_path"] = ""
                    attachment["text_preview"] = ""
            save_tenant_state(root, "local-default", state)
            status, preview = handle_agent_post(
                root,
                "/api/life-os/knowledge/context-preview",
                {"tenant_id": "local-default", "project_id": "life-os-plane"},
            )
            attachments_by_name = {attachment.get("filename"): attachment for attachment in preview["attachments"]}
            analysis_attachment = attachments_by_name["analysis.py"]
            resolved_attachment, resolved_path = resolve_project_attachment_file(
                root,
                tenant_id="local-default",
                project_id="life-os-plane",
                attachment_id=analysis_attachment["id"],
            )
            text_attachment, text_path = resolve_project_attachment_text(
                root,
                tenant_id="local-default",
                project_id="life-os-plane",
                attachment_id=analysis_attachment["id"],
            )
            resolved_bytes = resolved_path.read_bytes()
            resolved_text = text_path.read_text(encoding="utf-8")
            stored_path = str(preview["attachments"][0]["stored_path"])
            pdf_packet_text = ""
            for attachment in preview["attachments"]:
                if attachment.get("filename") == "paper.pdf":
                    pdf_packet_text = (root / attachment["extracted_text_path"]).read_text(encoding="utf-8")
            prompt = build_issue_agent_prompt(
                root,
                "LIFE-1",
                {"id": "LIFE-1", "title": "Use project files", "project_id": "life-os-plane"},
                "",
                {"provider": "codex_cli", "sandbox": "workspace-write", "plan": {}},
            )

            captured: dict[str, str] = {}

            def fake_run(command, **kwargs):
                captured["input"] = kwargs.get("input") or ""
                output_path = Path(command[command.index("--output-last-message") + 1])
                output_path.write_text("Used PDF_CONTEXT_MARKER and DOCX_CONTEXT_MARKER.", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with (
                patch("life_os_core.agent_bridge.shutil.which", return_value="/usr/local/bin/codex"),
                patch("life_os_core.agent_bridge.subprocess.run", side_effect=fake_run),
            ):
                wiki_status, wiki_response = handle_agent_post(
                    root,
                    "/api/life-os/wiki-agent/ask",
                    {
                        "tenant_id": "local-default",
                        "project_id": "life-os-plane",
                        "page_id": "WIKI-1",
                        "selected_text": "Project file markers",
                        "selection_anchor": "occurrence:0",
                        "prompt": "Use the attached project files.",
                        "provider": "codex_cli",
                        "execute_provider": True,
                    },
                )
            download = resolve_download(root, f"/life-files/{stored_path}")
            traversal = resolve_download(root, "/life-files/../profile.md")

        serialized = json.dumps(preview, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertIn("/api/life-os/knowledge/project-files/", analysis_attachment["open_url"])
        self.assertIn("/open?tenant_id=local-default&project_id=life-os-plane", analysis_attachment["open_url"])
        self.assertIn("/download?tenant_id=local-default&project_id=life-os-plane", analysis_attachment["download_url"])
        self.assertIn("/text?tenant_id=local-default&project_id=life-os-plane", analysis_attachment["text_url"])
        self.assertEqual(resolved_attachment["filename"], "analysis.py")
        self.assertEqual(text_attachment["filename"], "analysis.py")
        self.assertEqual(resolved_bytes, b"PROJECT_CODE_MARKER = 'available to agents'\n")
        self.assertIn("PROJECT_CODE_MARKER", resolved_text)
        self.assertIn("analysis.py", serialized)
        self.assertIn("PROJECT_CODE_MARKER", serialized)
        self.assertIn("paper.pdf", serialized)
        self.assertIn("PDF_CONTEXT_MARKER", serialized)
        self.assertIn("id: life_os_plane_", pdf_packet_text)
        self.assertNotIn("id: life-os-plane_", pdf_packet_text)
        self.assertIn("brief.docx", serialized)
        self.assertIn("DOCX_CONTEXT_MARKER", serialized)
        self.assertIn("application/vnd.openxmlformats-officedocument.wordprocessingml.document", serialized)
        self.assertNotIn("pending_extraction", serialized)
        self.assertIn("PROJECT_CODE_MARKER", prompt)
        self.assertIn("paper.pdf", prompt)
        self.assertIn("PDF_CONTEXT_MARKER", prompt)
        self.assertIn("DOCX_CONTEXT_MARKER", prompt)
        self.assertEqual(wiki_status, 200)
        self.assertEqual(wiki_response["execution"], "codex_cli")
        self.assertIn("AgentContextPacket", captured["input"])
        self.assertNotIn("PROJECT_CODE_MARKER", captured["input"])
        self.assertNotIn("paper.pdf", captured["input"])
        self.assertNotIn("PDF_CONTEXT_MARKER", captured["input"])
        self.assertNotIn("DOCX_CONTEXT_MARKER", captured["input"])
        self.assertIsNotNone(download)
        self.assertIsNone(traversal)

    def test_project_file_delete_removes_record_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "local-default",
                    "user_id": "alex",
                    "project": {"id": "life-os-plane", "title": "Life OS Plane"},
                },
            )
            _, ingest_response = handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "filename": "delete-me.md",
                    "content_type": "text/markdown",
                    "text": "DELETE_ME_MARKER",
                },
            )
            attachment = ingest_response["attachment"]
            _, file_path = resolve_project_attachment_file(
                root,
                tenant_id="local-default",
                project_id="life-os-plane",
                attachment_id=attachment["id"],
            )
            extracted_path = root / attachment["extracted_text_path"]
            delete_response = delete_project_file_context(
                root,
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "attachment_id": attachment["id"],
                },
            )
            status, preview = handle_agent_post(
                root,
                "/api/life-os/knowledge/context-preview",
                {"tenant_id": "local-default", "project_id": "life-os-plane"},
            )
            self.assertTrue(delete_response["ok"])
            self.assertEqual(status, 200)
            self.assertFalse(file_path.exists())
            self.assertFalse(extracted_path.exists())
            self.assertNotIn("delete-me.md", json.dumps(preview, ensure_ascii=False))
            with self.assertRaises(ValueError):
                resolve_project_attachment_file(
                    root,
                    tenant_id="local-default",
                    project_id="life-os-plane",
                    attachment_id=attachment["id"],
                )

    def test_agent_context_preview_exposes_unified_context_without_auto_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notes/user").mkdir(parents=True)
            (root / "projects").mkdir(parents=True)
            (root / "profile.md").write_text("# Profile\n\nAlex uses Life OS for second brain work.\n", encoding="utf-8")
            (root / "notes/user/personal_model.md").write_text("# Personal Model\n\nAlex likes useful context routing.\n", encoding="utf-8")
            (root / "projects/life-os.md").write_text("# Life OS\n\nPlane-backed second brain project.\n", encoding="utf-8")
            handle_agent_post(
                root,
                "/api/life-os/tenants/bootstrap",
                {
                    "tenant_id": "local-default",
                    "user_id": "alex",
                    "profile": {"summary": "Alex likes agent second brain workflows."},
                    "project": {"id": "life-os-plane", "title": "Life OS Plane"},
                },
            )
            _, ingest_response = handle_agent_post(
                root,
                "/api/life-os/knowledge/project-files/ingest",
                {
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "filename": "agent-context.md",
                    "content_type": "text/markdown",
                    "text": "AGENT_CONTEXT_FILE_MARKER",
                },
            )
            attachment_id = ingest_response["attachment"]["id"]
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-context/preview",
                {
                    "surface": "wiki_selection",
                    "tenant_id": "local-default",
                    "project_id": "life-os-plane",
                    "selected_text": "Помоги продумать second brain",
                    "query": "какие skills и markdown нужны?",
                    "selected_attachment_ids": [attachment_id],
                    "include_project_attachments": False,
                },
            )

        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(response["schema_version"], "life-os-agent-context-preview/v1")
        self.assertEqual(response["surface"], "wiki_selection")
        self.assertEqual(response["project_files_mode"], "explicit_selection")
        self.assertIn("answer-harness", response["skill_ids"])
        self.assertTrue(response["markdown"])
        self.assertEqual(response["selected_project_files"][0]["filename"], "agent-context.md")
        self.assertEqual(response["available_project_files"][0]["filename"], "agent-context.md")
        self.assertEqual(response["packet"]["project_context_files"], [])

    def test_wiki_agent_prompt_does_not_auto_include_tenant_project_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for tenant_id, text in [
                ("tenant-a", "TENANT_A_CONTEXT: project attachment for Alex."),
                ("tenant-b", "TENANT_B_CONTEXT: another user's attachment."),
            ]:
                handle_agent_post(
                    root,
                    "/api/life-os/tenants/bootstrap",
                    {
                        "tenant_id": tenant_id,
                        "user_id": f"user-{tenant_id}",
                        "profile": {"summary": f"profile for {tenant_id}"},
                        "project": {"id": "life-os", "title": "Life OS"},
                    },
                )
                handle_agent_post(
                    root,
                    "/api/life-os/knowledge/project-files/ingest",
                    {
                        "tenant_id": tenant_id,
                        "project_id": "life-os",
                        "filename": f"{tenant_id}.md",
                        "content_type": "text/markdown",
                        "text": text,
                    },
                )

            captured: dict[str, str] = {}

            def fake_run(command, **kwargs):
                captured["input"] = kwargs.get("input") or ""
                output_path = Path(command[command.index("--output-last-message") + 1])
                output_path.write_text("Used tenant scoped project file context.", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with (
                patch("life_os_core.agent_bridge.shutil.which", return_value="/usr/local/bin/codex"),
                patch("life_os_core.agent_bridge.subprocess.run", side_effect=fake_run),
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/wiki-agent/ask",
                    {
                        "tenant_id": "tenant-a",
                        "project_id": "life-os",
                        "page_id": "WIKI-1",
                        "selected_text": "Project file context",
                        "selection_anchor": "occurrence:0",
                        "prompt": "Ответь с учетом файлов этого проекта.",
                        "provider": "codex_cli",
                        "execute_provider": True,
                    },
                )

        self.assertEqual(status, 200)
        self.assertEqual(response["execution"], "codex_cli")
        self.assertNotIn("TENANT_A_CONTEXT", captured["input"])
        self.assertNotIn("TENANT_B_CONTEXT", captured["input"])
        state = load_tenant_state(root, "tenant-a")
        self.assertEqual(state["tenant"]["id"], "tenant-a")


class PilotStateTest(unittest.TestCase):
    def test_default_state_has_clickable_plane_seed_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = load_pilot_state(Path(tmp))
        self.assertEqual(state["project"]["id"], "life-os-plane")
        self.assertGreaterEqual(len(state["workItems"]), 2)
        self.assertGreaterEqual(len(state["wikiPages"]), 2)
        self.assertGreaterEqual(len(state["agentRuns"]), 1)

    def test_work_item_upsert_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            updated = upsert_pilot_item(
                root,
                "workItems",
                {
                    "id": "LIFE-99",
                    "title": "Editable Plane item",
                    "status": "Backlog",
                    "priority": "Low",
                    "provider": "codex_cli",
                    "externalId": "editable_plane_item",
                    "contextQuery": "test",
                    "description": "Saved through backend.",
                    "acceptance": "Reload includes the edit.",
                },
            )
            reloaded = load_pilot_state(root)
        self.assertTrue(any(item["id"] == "LIFE-99" for item in updated["workItems"]))
        self.assertTrue(any(item["title"] == "Editable Plane item" for item in reloaded["workItems"]))

    def test_prepare_agent_run_creates_dry_run_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = prepare_agent_run(Path(tmp), "LIFE-1")
        latest = state["agentRuns"][0]
        self.assertEqual(latest["workItemId"], "LIFE-1")
        self.assertEqual(latest["status"], "Ready")
        self.assertTrue(latest["commandPreview"])

    def test_pilot_state_recovers_trailing_json_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upsert_pilot_item(root, "wikiPages", {"id": "WIKI-99", "title": "Recovered page"})
            state_path = root / "projects/life-os/artifacts/plane-pilot-state.json"
            state_path.write_text(state_path.read_text(encoding="utf-8") + "}\n", encoding="utf-8")
            state = load_pilot_state(root)
        self.assertTrue(any(item["id"] == "WIKI-99" for item in state["wikiPages"]))

    def test_pilot_state_upsert_is_safe_for_parallel_autosaves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def save(index: int) -> None:
                upsert_pilot_item(
                    root,
                    "wikiPages",
                    {
                        "id": "WIKI-99",
                        "title": "Parallel autosave page",
                        "status": "Active",
                        "body": f"autosave {index}",
                    },
                )

            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(save, range(12)))
            state = load_pilot_state(root)
        pages = [item for item in state["wikiPages"] if item["id"] == "WIKI-99"]
        self.assertEqual(len(pages), 1)
        self.assertTrue(pages[0]["body"].startswith("autosave "))


class PlaneAdapterTest(unittest.TestCase):
    def test_native_plane_workspace_and_project_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace_status, workspaces = handle_plane_get(root, "/api/users/me/workspaces/", {})
            project_status, project = handle_plane_get(root, "/api/workspaces/life-os/projects/life-os-plane/", {})
        self.assertEqual(workspace_status, 200)
        self.assertEqual(workspaces[0]["slug"], "life-os")
        self.assertEqual(project_status, 200)
        self.assertEqual(project["id"], "life-os-plane")
        self.assertTrue(project["page_view"])

    def test_life_os_instance_exposes_local_agent_ai(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, instance = handle_plane_get(Path(tmp), "/api/instances/", {})
        self.assertEqual(status, 200)
        self.assertTrue(instance["config"]["has_llm_configured"])

    def test_plane_ai_assistant_returns_plane_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, response = handle_agent_post(
                Path(tmp),
                "/api/workspaces/life-os/ai-assistant/",
                {
                    "task": "Структурируй текст тикета.",
                    "prompt": "как купить кавалера?",
                    "provider": "codex_cli",
                },
            )
        self.assertEqual(status, 200)
        self.assertIn("response", response)
        self.assertIn("response_html", response)
        self.assertIn("## Цель", response["response"])
        self.assertIn("## План проверки", response["response"])
        self.assertIn("## Критерии готовности", response["response"])
        self.assertIn("город", response["response"].lower())
        self.assertIn("<h2>Цель</h2>", response["response_html"])
        self.assertIn("<ul>", response["response_html"])
        self.assertNotIn("Name the relevant context/files", response["response"])
        self.assertNotIn("Proposed Work", response["response"])
        self.assertNotIn("короткого Plane work item", response["response"])

    def test_plane_ai_assistant_structures_manual_ai_prompt_without_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, response = handle_agent_post(
                Path(tmp),
                "/api/workspaces/life-os/ai-assistant/",
                {
                    "task": "найди конкурентов plane",
                    "prompt": "",
                    "provider": "codex_cli",
                },
            )
        self.assertEqual(status, 200)
        self.assertIn("## Цель", response["response"])
        self.assertIn("найди конкурентов plane", response["response"].lower())
        self.assertIn("рынок", response["response"].lower())
        self.assertNotIn("короткого Plane work item", response["response"])

    def test_plane_ai_assistant_rewrites_text_draft_without_generic_checklist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, response = handle_agent_post(
                Path(tmp),
                "/api/workspaces/life-os/ai-assistant/",
                {
                    "task": "Структурируй текст тикета.",
                    "prompt": "написать текст\n\nесть драфт, надо переписать его в полноценный текст",
                    "provider": "codex_cli",
                },
            )
        self.assertEqual(status, 200)
        self.assertIn("## Текст", response["response"])
        self.assertIn("полноценный текст", response["response"].lower())
        self.assertNotIn("Разложить запрос", response["response"])
        self.assertNotIn("Какой формат результата нужен", response["response"])

    def test_editor_rephrase_endpoint_returns_plain_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, response = handle_agent_post(
                Path(tmp),
                "/api/workspaces/life-os/rephrase-grammar/",
                {
                    "task": "ASK_ANYTHING",
                    "text_input": "Selected wiki fragment",
                    "prompt": "Check reasoning",
                    "provider": "claude_code",
                },
        )
        self.assertEqual(status, 200)
        self.assertIn("## Ответ", response["response"])
        self.assertIn("Selected wiki fragment", response["response"])

    def test_wiki_agent_chat_persists_per_page_and_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_agent_post(
                root,
                "/api/life-os/wiki-agent/ask",
                {
                    "page_id": "WIKI-1",
                    "selected_text": "Selected wiki fragment",
                    "selection_anchor": "occurrence:0",
                    "prompt": "Проверь логику",
                    "depth": "minute",
                    "provider": "codex_cli",
                },
            )
            reloaded = wiki_thread_payload(root, "WIKI-1", "Selected wiki fragment", "occurrence:0")
            threads = wiki_threads_payload(root, "WIKI-1")

        self.assertEqual(status, 200)
        self.assertEqual(response["depth"], "minute")
        self.assertEqual(response["thread"]["id"], reloaded["thread"]["id"])
        self.assertEqual([message["role"] for message in reloaded["thread"]["messages"]], ["user", "agent"])
        self.assertEqual(reloaded["thread"]["messages"][0]["depth"], "minute")
        self.assertEqual(reloaded["thread"]["selectionAnchor"], "occurrence:0")
        self.assertIn("Проверь логику", reloaded["thread"]["messages"][0]["text"])
        self.assertTrue(reloaded["thread"]["messages"][1]["text"])
        self.assertEqual(len(threads["threads"]), 1)
        self.assertEqual(threads["threads"][0]["selectionAnchor"], "occurrence:0")
        self.assertEqual(threads["threads"][0]["selectionText"], "Selected wiki fragment")

    def test_wiki_agent_chat_distinguishes_same_text_by_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_status, first_response = handle_agent_post(
                root,
                "/api/life-os/wiki-agent/ask",
                {
                    "page_id": "WIKI-1",
                    "selected_text": "Repeated selection",
                    "selection_anchor": "occurrence:0",
                    "prompt": "First question",
                    "provider": "codex_cli",
                },
            )
            second_status, second_response = handle_agent_post(
                root,
                "/api/life-os/wiki-agent/ask",
                {
                    "page_id": "WIKI-1",
                    "selected_text": "Repeated selection",
                    "selection_anchor": "occurrence:1",
                    "prompt": "Second question",
                    "provider": "codex_cli",
                },
            )
            threads = wiki_threads_payload(root, "WIKI-1")

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)
        self.assertNotEqual(first_response["thread"]["id"], second_response["thread"]["id"])
        self.assertEqual({thread["selectionAnchor"] for thread in threads["threads"]}, {"occurrence:0", "occurrence:1"})

    def test_wiki_agent_fallback_does_not_expose_internal_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_agent_post(
                root,
                "/api/life-os/wiki-agent/ask",
                {
                    "page_id": "WIKI-1",
                    "selected_text": "то ты думаешь про кавалерчиков?",
                    "selection_anchor": "occurrence:0",
                    "prompt": "Ответь одним коротким предложением",
                    "provider": "codex_cli",
                },
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/wiki-agent/ask",
                {
                    "page_id": "WIKI-1",
                    "selected_text": "то ты думаешь про кавалерчиков?",
                    "selection_anchor": "occurrence:0",
                    "prompt": "исследуй кавалеров породу",
                    "depth": "deep",
                    "provider": "codex_cli",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(response["execution"], "not_executed")
        self.assertTrue(response["execution_error"])
        self.assertIn("AI не ответил", response["response"])
        self.assertNotIn("По выделенному фрагменту", response["response"])
        self.assertNotIn("Depth mode:", response["response"])
        self.assertNotIn("Previous chat:", response["response"])
        self.assertNotIn("Ответь одним коротким предложением", response["response"])

    def test_wiki_agent_execute_prompt_includes_personal_and_project_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notes/user").mkdir(parents=True)
            (root / ".agents/skills/answer-harness").mkdir(parents=True)
            (root / ".agents/skills/personal-operating-system").mkdir(parents=True)
            (root / "projects/life-os").mkdir(parents=True)
            (root / "inbox/2026-05").mkdir(parents=True)
            (root / "profile.md").write_text("# Profile\n\nAlex is a 21-year-old ML engineer.\n", encoding="utf-8")
            (root / "notes/answer-contract.md").write_text("# Answer Contract\n\nRead profile.md first.\n", encoding="utf-8")
            (root / "notes/user/personal_model.md").write_text("# Personal Model\n\nAlex likes ML, economics, science, agency, and relocation optionality.\n", encoding="utf-8")
            (root / ".agents/skills/answer-harness/SKILL.md").write_text("# Answer Harness\n\nReconstruct the real question.\n", encoding="utf-8")
            (root / ".agents/skills/personal-operating-system/SKILL.md").write_text("# Personal OS\n\nUse for Life OS questions.\n", encoding="utf-8")
            (root / "projects/life-os.md").write_text("# Life OS\n\nSecond brain and agent control plane.\n", encoding="utf-8")
            (root / "projects/life-os/_index.md").write_text("# Life OS Index\n\nPlane wiki and tasks.\n", encoding="utf-8")
            (root / "inbox/2026-05/raw.md").write_text("Старое raw-сообщение: мне 22 года, я работаю ML engineer.\n", encoding="utf-8")

            captured: dict[str, str] = {}

            def fake_run(command, **kwargs):
                captured["input"] = kwargs.get("input") or ""
                output_path = Path(command[command.index("--output-last-message") + 1])
                output_path.write_text("Profile says Alex is 21 and likes ML/economics/science/agency.", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with (
                patch("life_os_core.agent_bridge.shutil.which", return_value="/usr/local/bin/codex"),
                patch("life_os_core.agent_bridge.subprocess.run", side_effect=fake_run),
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/wiki-agent/ask",
                    {
                        "page_id": "WIKI-1",
                        "selected_text": "Расскажи, что я за человек",
                        "selection_anchor": "occurrence:0",
                        "prompt": "используй .md обо мне, сколько мне лет, что мне нравится?",
                        "provider": "codex_cli",
                        "execute_provider": True,
                    },
                )

        self.assertEqual(status, 200)
        self.assertEqual(response["execution"], "codex_cli")
        self.assertIn("Alex is 21", response["response"])
        prompt = captured["input"]
        self.assertIn("profile.md", prompt)
        self.assertIn("Alex is a 21-year-old ML engineer", prompt)
        self.assertIn("notes/answer-contract.md", prompt)
        self.assertIn("notes/user/personal_model.md", prompt)
        self.assertIn("projects/life-os.md", prompt)
        self.assertIn("inbox/2026-05/raw.md", prompt)
        self.assertIn("мне 22 года", prompt)
        self.assertIn("Latest user question: используй .md обо мне", prompt)

    def test_run_preview_includes_product_skills_for_product_ticket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ticket_dir = root / "projects/life-os/tickets"
            ticket_dir.mkdir(parents=True)
            ticket_path = ticket_dir / "2026-06-04-validate-wiki-ai-ux.md"
            ticket_path.write_text(
                """---
id: life_os_2026_06_04_validate_wiki_ai_ux
type: task
status: active
privacy: sensitive
updated: 2026-06-04
---

# Validate Wiki AI UX

## Goal

Проверить продуктовую идею: выделение текста в Plane wiki должно открывать Ask Agent через промежуточную кнопку, а не сразу чат.

## Acceptance Criteria

- Есть UX verdict.
- Есть минимальный experiment.
""",
                encoding="utf-8",
            )
            status, response = handle_agent_post(
                root,
                "/api/runs/preview",
                {
                    "path": "projects/life-os/tickets/2026-06-04-validate-wiki-ai-ux.md",
                    "provider": "codex_cli",
                    "repo_id": "life_os",
                },
            )

        self.assertEqual(status, 200)
        skills = response["prompt_packet"]["skills"]
        self.assertIn("product-idea-triage", skills)
        self.assertIn("product-discovery-research", skills)
        self.assertIn("product-experiment-design", skills)
        self.assertIn("frontend-implementation-qa", skills)
        self.assertIn("coding-test-first", skills)
        self.assertNotIn("coding-provider-adapter", skills)

    def test_ai_assistant_can_execute_codex_cli_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def fake_run(command, **kwargs):
                output_path = Path(command[command.index("--output-last-message") + 1])
                output_path.write_text("Codex generated a useful Plane draft.", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with (
                patch.dict(os.environ, {"LIFE_OS_ENABLE_CODEX_CLI": "1"}, clear=False),
                patch("life_os_core.agent_bridge.shutil.which", return_value="/usr/local/bin/codex"),
                patch("life_os_core.agent_bridge.subprocess.run", side_effect=fake_run) as run_mock,
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/workspaces/life-os/ai-assistant/",
                    {
                        "task": "Generate a proper description for this work item.",
                        "prompt": "Build wiki AI integration",
                        "provider": "codex_cli",
                    },
                )

            run_file = root / response["run_path"]
            self.assertTrue(run_file.read_text(encoding="utf-8").startswith("---\n"))

        self.assertEqual(status, 200)
        self.assertEqual(response["execution"], "codex_cli")
        self.assertEqual(response["response"], "Codex generated a useful Plane draft.")
        command = run_mock.call_args.args[0]
        self.assertEqual(command[:3], ["/usr/local/bin/codex", "exec", "--sandbox"])
        self.assertIn("read-only", command)
        self.assertNotIsInstance(command, str)

    def test_ai_assistant_codex_prompt_includes_relevant_skills_for_text_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".agents/skills/answer-harness").mkdir(parents=True)
            (root / ".agents/skills/answer-harness/SKILL.md").write_text(
                "# Answer Harness\n\nAnswer directly and avoid generic templates.\n",
                encoding="utf-8",
            )
            captured_prompt: dict[str, str] = {}

            def fake_run(command, **kwargs):
                captured_prompt["text"] = kwargs["input"]
                output_path = Path(command[command.index("--output-last-message") + 1])
                output_path.write_text("Полноценный текст, переписанный из черновика.", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")

            with (
                patch("life_os_core.agent_bridge.shutil.which", return_value="/usr/local/bin/codex"),
                patch("life_os_core.agent_bridge.subprocess.run", side_effect=fake_run),
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/workspaces/life-os/ai-assistant/",
                    {
                        "task": "Структурируй текст тикета.",
                        "prompt": "написать текст\n\nесть драфт, надо переписать его в полноценный текст",
                        "provider": "codex_cli",
                        "execute_provider": True,
                        "require_provider": True,
                    },
                )

        self.assertEqual(status, 200)
        self.assertEqual(response["execution"], "codex_cli")
        self.assertIn("answer-harness", response["skills"])
        self.assertIn("Полноценный текст", response["response"])
        self.assertIn("## Relevant skills", captured_prompt["text"])
        self.assertIn(".agents/skills/answer-harness/SKILL.md", captured_prompt["text"])
        self.assertIn("Rewrite/editing mode", captured_prompt["text"])
        self.assertIn("## Текст", captured_prompt["text"])
        self.assertNotIn("## План проверки / Check Plan", captured_prompt["text"])

    def test_ai_assistant_rejects_unknown_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                handle_agent_post(
                    Path(tmp),
                    "/api/workspaces/life-os/ai-assistant/",
                    {"task": "test", "prompt": "test", "provider": "random-agent"},
                )

    def test_native_plane_issues_contract_uses_pilot_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/issues/",
                {"group_by": ["state"]},
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["grouped_by"], "state")
        self.assertIn("state-ready", response["results"])
        self.assertGreaterEqual(response["total_count"], 2)

    def test_native_plane_issue_identifier_routes_open_real_work_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            browse_status, browse_issue = handle_plane_get(root, "/api/workspaces/life-os/work-items/LIFE-1/", {})
            meta_status, meta = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/meta/",
                {},
            )
        self.assertEqual(browse_status, 200)
        self.assertEqual(browse_issue["id"], "LIFE-1")
        self.assertEqual(browse_issue["project_id"], "life-os-plane")
        self.assertEqual(meta_status, 200)
        self.assertEqual(meta, {"sequence_id": 1, "project_identifier": "LIFE"})

    def test_native_plane_issue_write_round_trips_to_pilot_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, issue = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/",
                {"name": "Native Plane task", "priority": "high", "state_id": "state-backlog"},
            )
            state = load_pilot_state(root)
        self.assertEqual(status, 200)
        self.assertEqual(issue["name"], "Native Plane task")
        self.assertTrue(any(item["title"] == "Native Plane task" for item in state["workItems"]))

    def test_native_plane_dynamic_project_board_and_wiki_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_status, created_project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Uplift", "identifier": "UPLIFT"},
            )
            project_id = created_project["id"]
            empty_status, empty_board = handle_plane_get(
                root,
                f"/api/workspaces/life-os/projects/{project_id}/issues/",
                {"group_by": ["state"]},
            )
            issue_status, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project_id}/issues/",
                {"name": "Dynamic project task", "priority": "none", "state_id": "state-ready"},
            )
            board_status, board = handle_plane_get(
                root,
                f"/api/workspaces/life-os/projects/{project_id}/issues/",
                {"group_by": ["state"]},
            )
            page_status, page = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project_id}/pages/",
                {"name": "Dynamic project wiki"},
            )
            pages_status, pages = handle_plane_get(
                root,
                f"/api/workspaces/life-os/projects/{project_id}/pages/",
                {},
            )

        self.assertEqual(project_status, 200)
        self.assertEqual(empty_status, 200)
        self.assertEqual(empty_board["grouped_by"], "state")
        self.assertEqual(empty_board["total_count"], 0)
        self.assertEqual(issue_status, 200)
        self.assertEqual(issue["project_id"], project_id)
        self.assertEqual(board_status, 200)
        self.assertEqual(board["total_count"], 1)
        self.assertEqual(board["results"]["state-ready"]["results"][0]["name"], "Dynamic project task")
        self.assertEqual(page_status, 200)
        self.assertEqual(page["project_ids"], [project_id])
        self.assertEqual(pages_status, 200)
        self.assertEqual([item["name"] for item in pages], ["Dynamic project wiki"])

    def test_plane_feedback_signals_become_feedback_event_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/",
                {
                    "label_ids": ["feedback-missed-validation", "feedback-needs-eval"],
                    "state_id": "state-review",
                },
            )
            comment_status, comment = handle_asset_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                {
                    "comment_html": (
                        "<p>Wanted: runtime verification before reporting done.</p>"
                        "<p>Got: code review only.</p>"
                        "<p>Gap: missed validation.</p>"
                        "<p>Remedy: make this an eval candidate.</p>"
                    ),
                },
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/feedback/candidates/from-plane",
                {
                    "issue_id": "LIFE-1",
                    "comment_id": comment["id"],
                    "status": "rejected",
                    "create": True,
                },
            )
            candidates = load_feedback_candidates(root)

        self.assertEqual(comment_status, 200)
        self.assertEqual(status, 200)
        candidate = response["candidate"]
        self.assertEqual(candidate["schema_version"], "feedback-event/v1")
        self.assertEqual(candidate["source"]["surface"], "plane")
        self.assertEqual(candidate["source"]["comment_id"], comment["id"])
        self.assertEqual(candidate["review_status"], "candidate")
        self.assertEqual(candidate["eval_status"], "candidate")
        self.assertEqual(candidate["target"], "eval-case")
        self.assertEqual(candidate["extraction"]["wanted"], "runtime verification before reporting done.")
        self.assertEqual(candidate["extraction"]["got"], "code review only.")
        self.assertEqual(candidate["extraction"]["gap"], "missed validation.")
        self.assertEqual(candidate["skill_lens"]["rubric_path"], "agent-system/feedback/skilllens-rubric.md")
        self.assertFalse(candidate["governance"]["skill_edits_allowed"])
        self.assertFalse(candidate["governance"]["prompt_edits_allowed"])
        self.assertTrue(candidate["governance"]["ledger_review_required"])
        self.assertEqual(candidates["candidates"][0]["id"], candidate["id"])

    def test_feedback_review_keeps_skill_diff_eval_and_approval_gated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_agent_post(
                root,
                "/api/life-os/feedback/candidates/from-plane",
                {
                    "issue_id": "LIFE-1",
                    "labels": ["wrong-skill"],
                    "comment_html": (
                        "<p>Wanted: use the feedback skill.</p>"
                        "<p>Got: generic implementation flow.</p>"
                        "<p>Gap: wrong skill selection.</p>"
                    ),
                    "create": True,
                },
            )
            candidate_id = response["candidate"]["id"]
            blocked_status, blocked = handle_agent_post(
                root,
                "/api/life-os/feedback/candidates/review",
                {
                    "candidate_id": candidate_id,
                    "review_status": "accepted",
                    "ledger_reviewed": True,
                    "proposed_skill_diff": "--- current\n+++ candidate\n@@\n+Use feedback skill.",
                    "target_path": ".agents/skills/answer-harness/SKILL.md",
                },
            )
            ready_status, ready = handle_agent_post(
                root,
                "/api/life-os/feedback/candidates/review",
                {
                    "candidate_id": candidate_id,
                    "review_status": "accepted",
                    "ledger_reviewed": True,
                    "eval_status": "locked",
                    "locked_eval_refs": ["agent-system/evals/locked.md#feedback-runtime-validation"],
                    "alex_approved": True,
                    "proposed_skill_diff": "--- current\n+++ candidate\n@@\n+Use feedback skill.",
                    "target_path": ".agents/skills/answer-harness/SKILL.md",
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(blocked_status, 200)
        self.assertEqual(blocked["candidate"]["skillopt_gate"]["merge_gate"], "blocked")
        self.assertFalse(blocked["candidate"]["governance"]["skill_edits_allowed"])
        self.assertEqual(ready_status, 200)
        self.assertEqual(ready["candidate"]["skillopt_gate"]["merge_gate"], "proposal_ready")
        self.assertFalse(ready["candidate"]["governance"]["skill_edits_allowed"])
        self.assertTrue(ready["candidate"]["proposal"]["requires_manual_apply"])

    def test_native_plane_pages_contract_uses_wiki_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, pages = handle_plane_get(root, "/api/workspaces/life-os/projects/life-os-plane/pages/", {})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(pages), 2)
        self.assertEqual(pages[0]["project_ids"], ["life-os-plane"])

    def test_native_plane_page_description_preserves_html_json_and_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = '<p>Saved image</p><img src="/api/assets/v2/workspaces/life-os/projects/life-os-plane/asset-123/" />'
            description_json = {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Saved image"}],
                    }
                ],
            }
            status, response = handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/description/",
                {"description_html": html, "description_json": description_json},
            )
            description_status, description = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/description/",
                {},
            )
            page_status, page = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/",
                {},
            )
            stored_page = next(item for item in load_pilot_state(root)["wikiPages"] if item["id"] == "WIKI-1")
        self.assertEqual(status, 200)
        self.assertEqual(description_status, 200)
        self.assertEqual(page_status, 200)
        self.assertIn("<img", response["description_html"])
        self.assertEqual(response["description_json"], description_json)
        self.assertIn("<img", description["description_html"])
        self.assertEqual(description["description_json"], description_json)
        self.assertIn("<img", page["description_html"])
        self.assertEqual(stored_page["body"], "Saved image")
        self.assertIn("<img", stored_page["bodyHtml"])

    def test_empty_page_description_recovers_uploaded_inline_image_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upsert_pilot_item(
                root,
                "wikiPages",
                {
                    "id": "WIKI-99",
                    "title": "Image-only page",
                    "status": "Active",
                    "body": "",
                    "bodyHtml": "<p class=\"editor-paragraph-block\"></p>",
                    "bodyJson": {"type": "doc", "content": [{"type": "paragraph"}]},
                },
            )
            status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/",
                {
                    "name": "inline-image.png",
                    "type": "image/png",
                    "size": 8,
                    "entity_type": "PAGE_DESCRIPTION",
                    "entity_identifier": "WIKI-99",
                },
            )
            asset_id = signed["asset_id"]
            handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"\x89PNG\r\n\x1a\n")
            handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            description_status, description = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-99/description/",
                {},
            )
        self.assertEqual(status, 200)
        self.assertEqual(description_status, 200)
        self.assertIn("image-component", description["description_html"])
        self.assertIn(asset_id, description["description_html"])
        self.assertEqual(description["description_json"]["content"][0]["type"], "imageComponent")
        self.assertEqual(description["description_json"]["content"][0]["attrs"]["src"], asset_id)

    def test_native_plane_page_archive_restore_and_delete_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_status, archive_response = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/archive/",
                {},
            )
            active_status, active_pages = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/",
                {},
            )
            archived_status, archived_pages = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/archived-pages/",
                {},
            )
            restore_status, _ = handle_plane_write(
                root,
                "DELETE",
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/archive/",
                {},
            )
            restored_status, restored_pages = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/",
                {},
            )
            delete_status, _ = handle_plane_write(
                root,
                "DELETE",
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/",
                {},
            )
            after_delete_status, after_delete_pages = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/",
                {},
            )
            deleted_page = next(item for item in load_pilot_state(root)["wikiPages"] if item["id"] == "WIKI-1")
        self.assertEqual(archive_status, 200)
        self.assertTrue(archive_response["archived_at"])
        self.assertEqual(active_status, 200)
        self.assertFalse(any(page["id"] == "WIKI-1" for page in active_pages))
        self.assertEqual(archived_status, 200)
        self.assertTrue(any(page["id"] == "WIKI-1" and page["archived_at"] for page in archived_pages))
        self.assertEqual(restore_status, 200)
        self.assertEqual(restored_status, 200)
        self.assertTrue(any(page["id"] == "WIKI-1" and not page["archived_at"] for page in restored_pages))
        self.assertEqual(delete_status, 200)
        self.assertEqual(after_delete_status, 200)
        self.assertFalse(any(page["id"] == "WIKI-1" for page in after_delete_pages))
        self.assertTrue(deleted_page["deletedAt"])

    def test_project_page_title_update_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/",
                {"name": "Renamed wiki note"},
            )
            get_status, page = handle_plane_get(
                root,
                "/api/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/",
                {},
            )
        self.assertEqual(status, 200)
        self.assertEqual(response["name"], "Renamed wiki note")
        self.assertEqual(get_status, 200)
        self.assertEqual(page["name"], "Renamed wiki note")

    def test_project_page_asset_upload_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/",
                {
                    "name": "wiki-image.png",
                    "type": "image/png",
                    "size": 8,
                    "entity_type": "PAGE_DESCRIPTION",
                    "entity_identifier": "WIKI-1",
                },
            )
            asset_id = signed["asset_id"]
            upload_status, _ = handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"\x89PNG\r\n\x1a\n")
            patch_status, _ = handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            download = resolve_download(root, f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/")
            durable_path = asset_file_path(root, asset_id)
            assets_status, assets = handle_plane_get(
                root,
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/attachments/",
                {},
            )
            self.assertEqual(status, 200)
            self.assertEqual(signed["upload_data"]["url"], f"/api/life-os/uploads/{asset_id}/")
            self.assertEqual(upload_status, 204)
            self.assertEqual(patch_status, 204)
            self.assertTrue(asset_exists(root, asset_id))
            self.assertIsNotNone(download)
            assert download is not None
            downloaded_asset, downloaded_path, force_download = download
            self.assertFalse(force_download)
            self.assertFalse(download_requires_auth(downloaded_asset, downloaded_path, force_download))
            self.assertTrue(download_requires_auth(downloaded_asset, downloaded_path, True))
            self.assertTrue(
                download_requires_auth(
                    {"attributes": {"name": "document.pdf", "type": "application/pdf"}},
                    root / "document.pdf",
                    False,
                )
            )
            durable_path.resolve().relative_to(root.resolve())
            self.assertTrue(durable_path.exists())
            self.assertEqual(assets_status, 200)
            self.assertEqual(assets[0]["attributes"]["name"], "wiki-image.png")
            delete_status, _ = handle_asset_write(
                root,
                "DELETE",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            after_delete_status, after_delete_assets = handle_plane_get(
                root,
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/pages/WIKI-1/attachments/",
                {},
            )
            self.assertEqual(delete_status, 204)
            self.assertEqual(after_delete_status, 200)
            self.assertFalse(any(asset["id"] == asset_id for asset in after_delete_assets))

    def test_project_cover_upload_round_trip_for_native_create_project_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/",
                {
                    "name": "project-cover.jpg",
                    "type": "image/jpeg",
                    "size": 4,
                    "entity_type": "PROJECT_COVER",
                    "entity_identifier": "",
                },
            )
            asset_id = signed["asset_id"]
            upload_status, _ = handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"\xff\xd8\xff\xd9")
            patch_status, _ = handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/{asset_id}/",
                {},
            )
            create_status, created_project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Cover Smoke", "identifier": "CSM", "cover_image_url": "/static/cover.png"},
            )
            bulk_status, _ = handle_asset_write(
                root,
                "POST",
                f"/api/assets/v2/workspaces/life-os/projects/{created_project['id']}/{created_project['id']}/bulk/",
                {"asset_ids": [asset_id]},
            )
            update_status, updated_project = handle_plane_write(
                root,
                "PATCH",
                f"/api/workspaces/life-os/projects/{created_project['id']}/",
                {"cover_image_url": signed["asset_url"]},
            )
            list_status, projects = handle_plane_get(root, "/api/workspaces/life-os/projects/", {})
            download = resolve_download(
                root,
                f"/api/assets/v2/workspaces/life-os/projects/{created_project['id']}/{asset_id}/",
            )
            exists_after_flow = asset_exists(root, asset_id)
            download_available = download is not None

        self.assertEqual(status, 200)
        self.assertEqual(upload_status, 204)
        self.assertEqual(patch_status, 204)
        self.assertEqual(create_status, 200)
        self.assertEqual(created_project["id"], "project-csm")
        self.assertEqual(created_project["identifier"], "CSM")
        self.assertEqual(bulk_status, 204)
        self.assertEqual(update_status, 200)
        self.assertEqual(updated_project["cover_image_url"], signed["asset_url"])
        self.assertEqual(list_status, 200)
        self.assertTrue(any(project["id"] == "project-csm" for project in projects))
        self.assertTrue(exists_after_flow)
        self.assertTrue(download_available)

    def test_project_cover_rejects_non_image_asset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                handle_asset_write(
                    Path(tmp),
                    "POST",
                    "/api/assets/v2/workspaces/life-os/",
                    {
                        "name": "not-a-cover.pdf",
                        "type": "application/pdf",
                        "size": 4,
                        "entity_type": "PROJECT_COVER",
                        "entity_identifier": "",
                    },
                )

    def test_workspace_asset_restore_makes_uploaded_image_available_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/",
                {
                    "name": "restored-inline-image.png",
                    "type": "image/png",
                    "size": 8,
                    "entity_type": "PAGE_DESCRIPTION",
                    "entity_identifier": "WIKI-1",
                },
            )
            asset_id = signed["asset_id"]
            handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"\x89PNG\r\n\x1a\n")
            handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            delete_status, _ = handle_asset_write(
                root,
                "DELETE",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            restore_status, restore_response = handle_asset_write(
                root,
                "POST",
                f"/api/assets/v2/workspaces/life-os/restore/{asset_id}/",
                {},
            )
            restored_exists = asset_exists(root, asset_id)
            download = resolve_download(root, f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/")
        self.assertEqual(status, 200)
        self.assertEqual(delete_status, 204)
        self.assertEqual(restore_status, 200)
        self.assertEqual(restore_response["asset_id"], asset_id)
        self.assertTrue(restored_exists)
        self.assertIsNotNone(download)

    def test_issue_attachment_upload_round_trip_updates_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/attachments/",
                {"name": "brief.pdf", "type": "application/pdf", "size": 9},
            )
            asset_id = signed["asset_id"]
            handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"%PDF-1.4\n")
            handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/attachments/{asset_id}/",
                {},
            )
            attachments = list_issue_attachments(root, "LIFE-1")
            _, issue = handle_plane_get(root, "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/", {})
            download = resolve_download(
                root,
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/attachments/{asset_id}/",
            )
            self.assertEqual(status, 200)
            self.assertEqual(signed["attachment"]["attributes"]["name"], "brief.pdf")
            self.assertEqual(len(attachments), 1)
            self.assertEqual(issue["attachment_count"], 1)
            self.assertEqual(issue["issue_attachments"][0]["attributes"]["name"], "brief.pdf")
            self.assertIsNotNone(download)

    def test_comment_and_comment_asset_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            comment_status, comment = handle_asset_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                {"comment_html": "<p>See attached image.</p>"},
            )
            asset_status, signed = handle_asset_write(
                root,
                "POST",
                "/api/assets/v2/workspaces/life-os/projects/life-os-plane/",
                {
                    "name": "comment-image.png",
                    "type": "image/png",
                    "size": 8,
                    "entity_type": "COMMENT_DESCRIPTION",
                    "entity_identifier": comment["id"],
                },
            )
            asset_id = signed["asset_id"]
            handle_upload_post(root, f"/api/life-os/uploads/{asset_id}/", b"\x89PNG\r\n\x1a\n")
            handle_asset_write(
                root,
                "PATCH",
                f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/",
                {},
            )
            history = comments_as_history(root, "LIFE-1")
            download = resolve_download(root, f"/api/assets/v2/workspaces/life-os/projects/life-os-plane/{asset_id}/")
            self.assertEqual(comment_status, 200)
            self.assertEqual(asset_status, 200)
            self.assertEqual(history[0]["comment_stripped"], "See attached image.")
            self.assertTrue(asset_exists(root, asset_id))
            self.assertIsNotNone(download)

    def test_agent_comment_preserves_external_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            comment_status, comment = handle_asset_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                {
                    "comment_html": "<p>Agent result.</p>",
                    "external_source": "life-os-agent",
                    "external_id": "run-123",
                },
            )
            history = comments_as_history(root, "LIFE-1")
        self.assertEqual(comment_status, 200)
        self.assertEqual(comment["external_source"], "life-os-agent")
        self.assertEqual(comment["external_id"], "run-123")
        self.assertEqual(history[0]["external_source"], "life-os-agent")
        self.assertEqual(history[0]["external_id"], "run-123")

    def test_agent_is_available_as_member_and_mention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            members_status, members = handle_plane_get(root, "/api/workspaces/life-os/members/", {})
            search_status, search = handle_plane_get(
                root,
                "/api/workspaces/life-os/entity-search/",
                {"query_type": ["user_mention"], "query": ["agent"]},
            )
        self.assertEqual(members_status, 200)
        self.assertTrue(any(member["member"]["id"] == AGENT_USER_ID for member in members))
        self.assertEqual(search_status, 200)
        self.assertEqual(search["user_mention"][0]["member__id"], AGENT_USER_ID)

    def test_assigning_agent_persists_and_prepares_agent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch_status, issue = handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/",
                {"assignee_ids": [AGENT_USER_ID]},
            )
            get_status, reloaded_issue = handle_plane_get(root, "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/", {})
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            history = comments_as_history(root, "LIFE-1")
        self.assertEqual(patch_status, 200)
        self.assertEqual(get_status, 200)
        self.assertIn(AGENT_USER_ID, issue["assignee_ids"])
        self.assertIn(AGENT_USER_ID, reloaded_issue["assignee_ids"])
        self.assertEqual(payload["active"][0]["status"], "waiting_for_approval")
        self.assertIn("coding-provider-adapter", payload["active"][0]["skillIds"])
        self.assertTrue(any(comment["external_source"] == "life-os-agent-preflight" for comment in history))
        self.assertIn("Planned skills", history[0]["comment_stripped"])

    def test_assigning_agent_in_dynamic_tenant_project_prepares_agent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = AuthUser(
                user_id="pauline",
                username="pauline",
                display_name="Pauline",
                tenant_id="tenant-pauline",
            )
            project_status, project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Kavalers", "identifier": "KAVALERS"},
                user_context=user,
            )
            issue_status, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/",
                {"name": "Уговорить мужа завести кавалерсика"},
                user_context=user,
            )
            patch_status, updated = handle_plane_write(
                root,
                "PATCH",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/{issue['id']}/",
                {"assignee_ids": [AGENT_USER_ID]},
                user_context=user,
            )
            tenant_state = load_pilot_state(root, scope="tenant-pauline")
            payload = agent_runs_payload(root, issue_id=issue["id"])
            history = comments_as_history(root, issue["id"])

        self.assertEqual(project_status, 200)
        self.assertEqual(issue_status, 200)
        self.assertEqual(patch_status, 200)
        self.assertEqual(project["identifier"], "KAVALERS")
        self.assertEqual(updated["project_id"], project["id"])
        self.assertIn(AGENT_USER_ID, updated["assignee_ids"])
        self.assertTrue(any(item["projectId"] == project["id"] for item in tenant_state["workItems"]))
        self.assertEqual(payload["active"][0]["status"], "waiting_for_approval")
        self.assertEqual(payload["active"][0]["plan"]["projectId"], project["id"])
        self.assertEqual(payload["active"][0]["plan"]["tenantId"], "tenant-pauline")
        self.assertTrue(any(comment["external_source"] == "life-os-agent-preflight" for comment in history))

    def test_issue_agent_threads_are_scoped_by_tenant_and_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = create_issue_agent_plan(
                root,
                "ISSUE-1",
                provider="codex_cli",
                source_prompt="First scoped prompt",
                plan={"tenantId": "tenant-a", "projectId": "project-a"},
            )
            second = create_issue_agent_plan(
                root,
                "ISSUE-1",
                provider="codex_cli",
                source_prompt="Second scoped prompt",
                plan={"tenantId": "tenant-b", "projectId": "project-b"},
            )
            state = load_agent_state(root)

        self.assertNotEqual(first["threadId"], second["threadId"])
        self.assertEqual(state["threads"][first["threadId"]]["tenantId"], "tenant-a")
        self.assertEqual(state["threads"][first["threadId"]]["projectId"], "project-a")
        self.assertEqual(state["threads"][second["threadId"]]["tenantId"], "tenant-b")
        self.assertEqual(state["threads"][second["threadId"]]["projectId"], "project-b")

    def test_dynamic_project_agent_preflight_infers_project_when_payload_omits_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = AuthUser(
                user_id="pauline",
                username="pauline",
                display_name="Pauline",
                tenant_id="tenant-pauline",
            )
            _, project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Kavalers", "identifier": "KAVALERS"},
                user_context=user,
            )
            _, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/",
                {"name": "Уговорить мужа завести кавалерсика"},
                user_context=user,
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {
                    "issue_id": issue["id"],
                    "tenant_id": "tenant-pauline",
                    "provider": "codex_cli",
                    "sandbox": "workspace-write",
                },
            )
            history = comments_as_history(root, issue["id"], project["id"])

        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["status"], "waiting_for_approval")
        self.assertEqual(response["plan"]["tenantId"], "tenant-pauline")
        self.assertEqual(response["plan"]["projectId"], project["id"])
        self.assertTrue(any(comment["external_source"] == "life-os-agent-preflight" for comment in history))

    def test_dynamic_project_agent_preflight_accepts_display_issue_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = AuthUser(
                user_id="pauline",
                username="pauline",
                display_name="Pauline",
                tenant_id="tenant-pauline",
            )
            _, project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Kavalers", "identifier": "KAVALERS"},
                user_context=user,
            )
            _, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/",
                {"name": "Уговорить мужа завести кавалерсика"},
                user_context=user,
            )
            display_id = f"{project['identifier']}-{issue['sequence_id']}"
            resolved_issue_id = resolve_pilot_issue_id(
                root,
                display_id,
                scope="tenant-pauline",
                project_id=project["id"],
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {
                    "issue_id": display_id,
                    "tenant_id": "tenant-pauline",
                    "project_id": project["id"],
                    "provider": "codex_cli",
                    "sandbox": "workspace-write",
                },
            )
            payload = agent_runs_payload(root, issue_id=issue["id"], project_id=project["id"], tenant_id="tenant-pauline")

        self.assertEqual(resolved_issue_id, issue["id"])
        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["issueId"], issue["id"])
        self.assertEqual(response["plan"]["issueId"], issue["id"])
        self.assertEqual(payload["active"][0]["id"], response["run"]["id"])

    def test_minimal_context_preview_does_not_pull_unmatched_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes = root / "notes"
            notes.mkdir(parents=True)
            (notes / "2026-05-16-video-evolution-birds-sperm-punctuated-equilibrium.md").write_text(
                "# Video Evolution Birds Sperm Punctuated Equilibrium\n\nUnrelated biology note.",
                encoding="utf-8",
            )
            preview = preview_context(root, "Уговорить мужа завести кавалерсика")

        self.assertEqual(preview.profile, "minimal")
        self.assertEqual(preview.included, [])

    def test_dynamic_project_comment_is_visible_in_issue_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = AuthUser(
                user_id="pauline",
                username="pauline",
                display_name="Pauline",
                tenant_id="tenant-pauline",
            )
            _, project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Kavalers", "identifier": "KAVALERS"},
                user_context=user,
            )
            _, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/",
                {"name": "Уговорить мужа завести кавалерсика"},
                user_context=user,
            )
            browse_status, browse_issue = handle_plane_get(
                root,
                f"/api/workspaces/life-os/work-items/{project['identifier']}-{issue['sequence_id']}/",
                {},
                user_context=user,
            )
            display_id = f"{project['identifier']}-{issue['sequence_id']}"
            comment_status, comment = handle_asset_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/{display_id}/comments/",
                {"comment_html": "<p>Нужно проверить аргументы.</p>"},
                tenant_scope="tenant-pauline",
            )
            history_status, history = handle_plane_get(
                root,
                f"/api/workspaces/life-os/projects/{project['id']}/issues/{issue['id']}/history/",
                {"activity_type": ["issue-comment"]},
                user_context=user,
            )
            comments_status, comments = handle_asset_get(
                root,
                f"/api/workspaces/life-os/projects/{project['id']}/issues/{display_id}/comments/",
                tenant_scope="tenant-pauline",
            )

        self.assertEqual(browse_status, 200)
        self.assertEqual(browse_issue["id"], issue["id"])
        self.assertEqual(browse_issue["project_id"], project["id"])
        self.assertEqual(comment_status, 200)
        self.assertEqual(history_status, 200)
        self.assertEqual(comments_status, 200)
        self.assertEqual(comment["project"], project["id"])
        self.assertEqual(comment["issue"], issue["id"])
        self.assertTrue(any(item["comment_stripped"] == "Нужно проверить аргументы." for item in history))
        self.assertTrue(any(item["comment_stripped"] == "Нужно проверить аргументы." for item in comments))

    def test_dynamic_project_agent_mention_creates_scoped_agent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user = AuthUser(
                user_id="pauline",
                username="pauline",
                display_name="Pauline",
                tenant_id="tenant-pauline",
            )
            _, project = handle_plane_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/",
                {"name": "Kavalers", "identifier": "KAVALERS"},
                user_context=user,
            )
            _, issue = handle_plane_write(
                root,
                "POST",
                f"/api/workspaces/life-os/projects/{project['id']}/issues/",
                {"name": "Уговорить мужа завести кавалерсика"},
                user_context=user,
            )
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                comment_status, _comment = handle_asset_write(
                    root,
                    "POST",
                    f"/api/workspaces/life-os/projects/{project['id']}/issues/{issue['id']}/comments/",
                    {"comment_html": f"<p>@Life OS Agent что думаешь?</p>"},
                )
            payload = agent_runs_payload(root, issue_id=issue["id"])
            history_status, history = handle_plane_get(
                root,
                f"/api/workspaces/life-os/projects/{project['id']}/issues/{issue['id']}/history/",
                {"activity_type": ["issue-comment"]},
                user_context=user,
            )

        self.assertEqual(comment_status, 200)
        self.assertEqual(history_status, 200)
        self.assertEqual(payload["active"][0]["status"], "queued")
        self.assertEqual(payload["active"][0]["plan"]["projectId"], project["id"])
        self.assertEqual(payload["active"][0]["plan"]["tenantId"], "tenant-pauline")
        self.assertTrue(any(item["comment_stripped"] == "@Life OS Agent что думаешь?" for item in history))

    def test_assigning_feedback_skillopt_task_selects_feedback_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upsert_pilot_item(
                root,
                "workItems",
                {
                    "id": "LIFE-77",
                    "title": "Add feedback candidate flow for SkillLens and SkillOpt",
                    "status": "Ready",
                    "priority": "Medium",
                    "description": "Use Plane comments to create SkillLens feedback candidates after agent runs.",
                    "contextQuery": "SkillLens SkillOpt feedback candidate flow",
                },
            )
            patch_status, _issue = handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-77/",
                {"assignee_ids": [AGENT_USER_ID]},
            )
            payload = agent_runs_payload(root, issue_id="LIFE-77")
            history = comments_as_history(root, "LIFE-77")

        self.assertEqual(patch_status, 200)
        self.assertEqual(payload["active"][0]["status"], "waiting_for_approval")
        self.assertIn("life-os-learn-from-feedback", payload["active"][0]["skillIds"])
        self.assertIn("life-os-dream-review", payload["active"][0]["skillIds"])
        self.assertNotIn("product-idea-triage", payload["active"][0]["skillIds"])
        self.assertEqual(history[0]["external_source"], "life-os-agent-preflight")
        self.assertEqual(history[0]["external_id"], payload["active"][0]["id"])

    def test_issue_html_patch_does_not_fold_generated_sections_into_description(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upsert_pilot_item(
                root,
                "workItems",
                {
                    "id": "LIFE-88",
                    "title": "Description round trip",
                    "status": "Ready",
                    "priority": "Medium",
                    "description": "User-visible brief.",
                    "acceptance": "Do not duplicate metadata.",
                    "contextQuery": "Codex assignment flow",
                },
            )
            _, current_issue = handle_plane_get(root, "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-88/", {})
            patch_status, patched_issue = handle_plane_write(
                root,
                "PATCH",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-88/",
                {
                    "description_html": current_issue["description_html"],
                    "assignee_ids": [AGENT_USER_ID],
                },
            )
            stored_item = next(item for item in load_pilot_state(root)["workItems"] if item["id"] == "LIFE-88")
        self.assertEqual(patch_status, 200)
        self.assertEqual(stored_item["description"], "User-visible brief.")
        self.assertEqual(patched_issue["description_html"].count("Acceptance:"), 1)
        self.assertEqual(patched_issue["description_html"].count("Context query:"), 1)

    def test_mentioning_agent_in_comment_creates_active_agent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                comment_status, comment = handle_asset_write(
                    root,
                    "POST",
                    "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                    {
                        "comment_html": (
                            f'<p><mention-component entity_identifier="{AGENT_USER_ID}" '
                            'entity_name="user_mention"></mention-component> help</p>'
                        )
                    },
                )
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            history = comments_as_history(root, "LIFE-1")

        self.assertEqual(comment_status, 200)
        self.assertEqual(len(history), 1)
        self.assertEqual(payload["active"][0]["sourceCommentId"], comment["id"])
        self.assertEqual(payload["active"][0]["status"], "queued")

    def test_agent_preflight_creates_waiting_run_and_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {
                    "issue_id": "LIFE-1",
                    "provider": "codex_cli",
                    "sandbox": "workspace-write",
                    "extra_instructions": "Use the smallest safe slice.",
                },
            )
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            history = comments_as_history(root, "LIFE-1")

        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["status"], "waiting_for_approval")
        self.assertEqual(payload["active"][0]["id"], response["run"]["id"])
        self.assertEqual(payload["active"][0]["status"], "waiting_for_approval")
        self.assertIn("coding-provider-adapter", response["plan"]["skillIds"])
        self.assertEqual(response["plan"]["contextProfile"], "execution")
        self.assertTrue(response["plan"]["excludedContext"])
        self.assertTrue(any(comment["external_source"] == "life-os-agent-preflight" for comment in history))

    def test_product_research_preflight_does_not_dump_default_coding_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upsert_pilot_item(
                root,
                "workItems",
                {
                    "id": "LIFE-77",
                    "title": "Research Plane competitors for Life OS",
                    "description": "Find competitors, compare positioning, and suggest what this product should learn from them.",
                    "acceptance": "Return a sourced competitor landscape. This is a research task only; do not edit code.",
                    "provider": "codex_cli",
                },
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-77", "provider": "codex_cli", "sandbox": "workspace-write"},
            )

        self.assertEqual(status, 200)
        self.assertIn("product-discovery-research", response["plan"]["skillIds"])
        self.assertIn("research-synthesis", response["plan"]["skillIds"])
        self.assertEqual(response["plan"]["webResearchPolicy"], "model_decides")
        self.assertNotIn("coding-feature-implementation", response["plan"]["skillIds"])
        self.assertNotIn("coding-provider-adapter", response["plan"]["skillIds"])

    def test_starting_preflighted_agent_run_requires_button_style_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, preflight = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            run_id = preflight["run"]["id"]
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                status, response = handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": run_id})
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            history = comments_as_history(root, "LIFE-1")

        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["status"], "queued")
        self.assertEqual(payload["active"][0]["status"], "queued")
        self.assertTrue(any(comment["external_source"] == "life-os-agent-run-start" for comment in history))

    def test_starting_queued_agent_run_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, preflight = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            run_id = preflight["run"]["id"]
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                first_status, first_response = handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": run_id})
                second_status, second_response = handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": run_id})
            history = comments_as_history(root, "LIFE-1")
            start_comments = [comment for comment in history if comment["external_source"] == "life-os-agent-run-start"]

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)
        self.assertEqual(first_response["run"]["status"], "queued")
        self.assertEqual(second_response["run"]["status"], "queued")
        self.assertEqual(len(start_comments), 1)

    def test_cancel_waiting_agent_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, preflight = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/cancel",
                {"run_id": preflight["run"]["id"]},
            )
            payload = agent_runs_payload(root, issue_id="LIFE-1")

        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["status"], "canceled")
        self.assertEqual(payload["active"], [])
        self.assertEqual(payload["recent"][0]["status"], "canceled")

    def test_retry_terminal_agent_run_creates_waiting_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, preflight = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            handle_agent_post(root, "/api/life-os/agent-runs/cancel", {"run_id": preflight["run"]["id"]})
            status, response = handle_agent_post(
                root,
                "/api/life-os/agent-runs/retry",
                {"run_id": preflight["run"]["id"]},
            )
            payload = agent_runs_payload(root, issue_id="LIFE-1")

        self.assertEqual(status, 200)
        self.assertEqual(response["run"]["status"], "waiting_for_approval")
        self.assertEqual(response["run"]["parentRunId"], preflight["run"]["id"])
        self.assertEqual(payload["active"][0]["id"], response["run"]["id"])

    def test_codex_timeout_env_allows_long_board_runs(self) -> None:
        with patch.dict(os.environ, {"LIFE_OS_CODEX_TIMEOUT_SECONDS": "600"}, clear=False):
            self.assertEqual(codex_timeout_seconds(), 600)

    def test_codex_timeout_defaults_to_long_agent_run(self) -> None:
        with patch.dict(os.environ, {"LIFE_OS_CODEX_TIMEOUT_SECONDS": ""}, clear=False):
            self.assertEqual(codex_timeout_seconds(), 1800)

    def test_codex_timeout_explicit_value_overrides_runner_default(self) -> None:
        with patch.dict(os.environ, {"LIFE_OS_CODEX_TIMEOUT_SECONDS": "90"}, clear=False):
            self.assertEqual(codex_timeout_seconds("240"), 240)

    def test_issue_agent_prompt_omits_life_os_control_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle_asset_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                {"comment_html": "<p>Human clarification should remain.</p>"},
            )
            handle_asset_write(
                root,
                "POST",
                "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                {
                    "comment_html": "<p><strong>Life OS Agent</strong> failed.</p><p>timeout should not be reprompted</p>",
                    "external_source": "life-os-agent-run",
                    "external_id": "ARUN-X",
                },
            )
            prompt = build_issue_agent_prompt(root, "LIFE-1", {"title": "Prompt filter"}, "source prompt", None)

        self.assertIn("Human clarification should remain.", prompt)
        self.assertNotIn("timeout should not be reprompted", prompt)
        self.assertNotIn("Life OS Agent failed", prompt)
        self.assertIn("Web research policy: model decides", prompt)
        self.assertIn("use web/search/network tools when the runtime provides them", prompt)
        self.assertIn("under 900 words", prompt)

    def test_starting_non_codex_headless_run_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, preflight = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "claude_code", "sandbox": "workspace-write"},
            )
            with self.assertRaises(ValueError):
                handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": preflight["run"]["id"]})

    def test_issue_agent_run_completion_writes_agent_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1", "LIFE_OS_ENABLE_CODEX_CLI": "0"}, clear=False):
                handle_asset_write(
                    root,
                    "POST",
                    "/api/workspaces/life-os/projects/life-os-plane/issues/LIFE-1/comments/",
                    {
                        "comment_html": (
                            f'<p><mention-component entity_identifier="{AGENT_USER_ID}" '
                            'entity_name="user_mention"></mention-component> Этот тикет надо делать?</p>'
                        )
                    },
                )
                run_id = agent_runs_payload(root, issue_id="LIFE-1")["active"][0]["id"]
                execute_issue_agent_run(root, run_id)
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            history = comments_as_history(root, "LIFE-1")

        self.assertEqual(payload["active"], [])
        self.assertEqual(payload["recent"][0]["status"], "completed")
        self.assertTrue(payload["recent"][0]["commentId"])
        self.assertTrue(any(comment["external_source"] == "life-os-agent-run" for comment in history))

    def test_agent_runs_recent_prefers_latest_update_over_creation_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, older = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            _, newer = handle_agent_post(
                root,
                "/api/life-os/agent-runs/preflight",
                {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
            )
            older_id = older["run"]["id"]
            newer_id = newer["run"]["id"]
            state = load_agent_state(root)
            state["runs"][older_id].update(
                {
                    "status": "completed",
                    "createdAt": "2026-06-08T09:00:00Z",
                    "completedAt": "2026-06-08T11:00:00Z",
                    "updatedAt": "2026-06-08T11:00:00Z",
                }
            )
            state["runs"][newer_id].update(
                {
                    "status": "completed",
                    "createdAt": "2026-06-08T10:00:00Z",
                    "completedAt": "2026-06-08T10:00:00Z",
                    "updatedAt": "2026-06-08T10:00:00Z",
                }
            )
            save_agent_state(root, state)
            payload = agent_runs_payload(root, issue_id="LIFE-1")

        self.assertEqual(payload["recent"][0]["id"], older_id)
        self.assertEqual(payload["recent"][1]["id"], newer_id)

    def test_issue_agent_run_exposes_codex_log_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "projects/life-os/runs/result.md"
            log = root / "projects/life-os/runs/result.transcript.txt"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text("agent result", encoding="utf-8")
            log.write_text("transcript output", encoding="utf-8")
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                _, preflight = handle_agent_post(
                    root,
                    "/api/life-os/agent-runs/preflight",
                    {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
                )
                run_id = preflight["run"]["id"]
                handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": run_id})
                with patch(
                    "life_os_core.agent_bridge.run_codex_cli_prompt",
                    return_value={
                        "response": "agent result",
                        "run_path": "projects/life-os/runs/result.md",
                        "log_path": "projects/life-os/runs/result.transcript.txt",
                    },
                ):
                    execute_issue_agent_run(root, run_id)
            artifacts = agent_run_artifacts_payload(root, run_id)
            log_payload = agent_run_log_payload(root, run_id)

        self.assertEqual(log_payload["log"], "transcript output")
        self.assertEqual(log_payload["url"], "/life-files/projects/life-os/runs/result.transcript.txt")
        self.assertEqual([item["kind"] for item in artifacts["artifacts"]], ["result", "log"])
        self.assertEqual(artifacts["artifacts"][0]["url"], "/life-files/projects/life-os/runs/result.md")

    def test_issue_agent_run_failure_keeps_codex_log_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "projects/life-os/runs/failure.transcript.txt"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("timeout transcript", encoding="utf-8")
            with patch.dict(os.environ, {"LIFE_OS_DISABLE_AGENT_BACKGROUND": "1"}, clear=False):
                _, preflight = handle_agent_post(
                    root,
                    "/api/life-os/agent-runs/preflight",
                    {"issue_id": "LIFE-1", "provider": "codex_cli", "sandbox": "workspace-write"},
                )
                run_id = preflight["run"]["id"]
                handle_agent_post(root, "/api/life-os/agent-runs/start", {"run_id": run_id})
                with patch(
                    "life_os_core.agent_bridge.run_codex_cli_prompt",
                    side_effect=ValueError(
                        "Codex CLI timed out after 240 seconds. Transcript: projects/life-os/runs/failure.transcript.txt"
                    ),
                ):
                    execute_issue_agent_run(root, run_id)
            payload = agent_runs_payload(root, issue_id="LIFE-1")
            artifacts = agent_run_artifacts_payload(root, run_id)
            log_payload = agent_run_log_payload(root, run_id)
            history = comments_as_history(root, "LIFE-1")

        self.assertEqual(payload["recent"][0]["status"], "failed")
        self.assertEqual(payload["recent"][0]["logPath"], "projects/life-os/runs/failure.transcript.txt")
        self.assertEqual(log_payload["log"], "timeout transcript")
        self.assertEqual([item["kind"] for item in artifacts["artifacts"]], ["log"])
        self.assertTrue(any("Open Codex log" in comment["comment_html"] for comment in history))

    def test_quality_smoke_dry_run_checks_real_question_skill_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status, response = handle_agent_post(
                root,
                "/api/life-os/quality/smoke",
                {"provider": "codex_cli", "execute_provider": False},
            )
            artifact_exists = (root / response["artifact_path"]).exists()

        self.assertEqual(status, 200)
        self.assertTrue(response["dry_run"])
        self.assertTrue(response["ok"])
        self.assertTrue(artifact_exists)
        cases = {case["id"]: case for case in response["cases"]}
        self.assertIn("career-risk-strategy", cases["masters"]["skills"])
        self.assertIn("academic-cv-admissions", cases["phd"]["skills"])
        self.assertIn("research-synthesis", cases["ai-economics"]["skills"])
        self.assertIn("architecture-boundary-review", cases["second-brain-prod"]["skills"])

    def test_quality_smoke_execute_flags_generic_or_failed_answers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch(
                "life_os_core.agent_bridge.agent_draft_response",
                return_value={
                    "response": "Разложить запрос на 2-4 проверяемых подзадачи.",
                    "execution": "codex_cli",
                    "run_path": "",
                    "log_path": "",
                    "execution_error": "",
                },
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/quality/smoke",
                    {"provider": "codex_cli", "execute_provider": True, "case_ids": ["second-brain-prod"]},
                )

        self.assertEqual(status, 200)
        self.assertFalse(response["ok"])
        self.assertIn("generic_template", response["cases"][0]["flags"])
        self.assertIn("too_short", response["cases"][0]["flags"])

    def test_quality_smoke_execute_accepts_substantive_codex_answer(self) -> None:
        good_response = (
            "Second brain prod readiness: start with tenant isolation, backend storage contracts, project files, "
            "and answer quality gates. Use profile.md and personal_model.md for personal context, then keep shared "
            "skills separate from user notes. The backend should store knowledge, runs, artifacts, and project "
            "attachments with clear ownership. For deployment, verify Docker compose locally, provider runner access, "
            "backup restore, auth/session boundaries, and smoke tests through Plane UI. This is enough to decide "
            "whether the second brain can move from local prototype to production without losing project context or "
            "mixing users. Next step: run one real Codex task, inspect logs, and check storage isolation."
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch(
                "life_os_core.agent_bridge.agent_draft_response",
                return_value={
                    "response": good_response,
                    "execution": "codex_cli",
                    "run_path": "projects/life-os/runs/good.md",
                    "log_path": "projects/life-os/runs/good.transcript.txt",
                    "execution_error": "",
                },
            ):
                status, response = handle_agent_post(
                    root,
                    "/api/life-os/quality/smoke",
                    {"provider": "codex_cli", "execute_provider": True, "case_ids": ["second-brain-prod"]},
                )
            artifact_exists = (root / response["artifact_path"]).exists()

        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertTrue(response["cases"][0]["response_checked"])
        self.assertEqual(response["cases"][0]["score"], 100)
        self.assertTrue(artifact_exists)

    def test_plane_ticket_handoff_is_provider_neutral(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ticket_status, ticket_response = handle_agent_post(
                root,
                "/api/tickets/from-plane",
                {
                    "create": True,
                    "plane_work_item": {
                        "id": "LIFE-77",
                        "name": "Run agent from Plane",
                        "description_html": "<p>Use Plane work item context.</p>",
                        "priority": "medium",
                    },
                },
            )
            ticket_path = ticket_response["ticket"]["path"]
            preview_status, preview = handle_agent_post(
                root,
                "/api/runs/preview",
                {"path": ticket_path, "provider": "claude_code", "repo_id": "life_os", "sandbox": "workspace-write"},
            )
            handoff_status, handoff = handle_agent_post(
                root,
                "/api/runs/handoff",
                {
                    "path": ticket_path,
                    "provider": "claude_code",
                    "repo_id": "life_os",
                    "sandbox": "workspace-write",
                    "include_prompt": True,
                },
            )
            handoff_exists = (root / handoff["handoff_path"]).exists()
        self.assertEqual(ticket_status, 200)
        self.assertEqual(preview_status, 200)
        self.assertEqual(preview["run_request"]["provider"], "claude_code")
        self.assertEqual(handoff_status, 200)
        self.assertEqual(handoff["provider"], "claude_code")
        self.assertTrue(handoff_exists)

    def test_dangerous_attachment_filename_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                handle_asset_write(
                    Path(tmp),
                    "POST",
                    "/api/assets/v2/workspaces/life-os/projects/life-os-plane/",
                    {
                        "name": "../token.png",
                        "type": "image/png",
                        "size": 8,
                        "entity_type": "PAGE_DESCRIPTION",
                        "entity_identifier": "WIKI-1",
                    },
                )


if __name__ == "__main__":
    unittest.main()
