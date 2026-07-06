"""Minimal Plane-shaped API adapter backed by Life OS pilot state."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .plane_assets import (
    AGENT_USER_ID,
    agent_lite,
    comments_as_history,
    handle_asset_get,
    handle_asset_write,
    issue_attachment_payload,
    list_issue_attachments,
    list_page_assets,
)
from .pilot_state import load_pilot_state, save_pilot_state, upsert_pilot_item

WORKSPACE_ID = "life-os-workspace"
WORKSPACE_SLUG = "life-os"
PROJECT_ID = "life-os-plane"
USER_ID = "life-os-user"
PROJECT_IDENTIFIER = "LIFE"
EMPTY_EDITOR_JSON = {"type": "doc", "content": []}

STATE_ORDER = ["Backlog", "Ready", "Running", "Review", "Done"]
STATE_BY_STATUS = {
    "Backlog": {"id": "state-backlog", "name": "Backlog", "group": "backlog", "color": "#64748b"},
    "Ready": {"id": "state-ready", "name": "Ready", "group": "unstarted", "color": "#3b82f6"},
    "Running": {"id": "state-running", "name": "Running", "group": "started", "color": "#f59e0b"},
    "Review": {"id": "state-review", "name": "Review", "group": "started", "color": "#22c55e"},
    "Done": {"id": "state-done", "name": "Done", "group": "completed", "color": "#64748b"},
}
STATUS_BY_STATE_ID = {value["id"]: status for status, value in STATE_BY_STATUS.items()}
FEEDBACK_LABELS = [
    ("feedback-bad-context", "bad-context", "#ef4444"),
    ("feedback-wrong-skill", "wrong-skill", "#f97316"),
    ("feedback-needs-eval", "needs-eval", "#3b82f6"),
    ("feedback-too-broad", "too-broad", "#a855f7"),
    ("feedback-missed-validation", "missed-validation", "#eab308"),
    ("feedback-good-pattern", "good-pattern", "#22c55e"),
]
FEEDBACK_LABEL_IDS = {label_id for label_id, _, _ in FEEDBACK_LABELS}


def handle_plane_get(root: Path, path: str, query: dict[str, list[str]], user_context: Any = None) -> tuple[int, object] | None:
    scope = plane_state_scope(user_context)
    state = load_pilot_state(root, scope=scope)
    asset_response = handle_asset_get(root, path, tenant_scope=scope)
    if asset_response:
        return asset_response

    if path == "/api/instances/":
        return 200, instance_info()
    if path == "/auth/get-csrf-token/":
        return 200, {"csrf_token": "life-os-dev-csrf"}
    if path == "/api/users/me/":
        return 200, user(user_context)
    if path == "/api/users/me/profile/":
        return 200, user_profile(user_context)
    if path == "/api/users/me/settings/":
        return 200, user_settings(user_context)
    if path == "/api/users/me/accounts/":
        return 200, []
    if path == "/api/users/me/instance-admin/":
        return 200, {"is_instance_admin": True}
    if path == "/api/users/me/workspaces/":
        return 200, [workspace(user_context)]
    if path == "/api/users/last-visited-workspace/":
        return 200, {"workspace_details": workspace(user_context), "project_details": [project_membership(user_context=user_context)]}
    if path == f"/api/users/me/workspaces/{WORKSPACE_SLUG}/project-roles/":
        return 200, {project_info["id"]: 20 for project_info in all_projects(state)}

    if path == f"/api/workspaces/{WORKSPACE_SLUG}/":
        return 200, workspace(user_context)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/workspace-members/me/":
        return 200, workspace_member_me(user_context)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/members/":
        return 200, [workspace_member(user_context), agent_workspace_member()]
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/states/":
        return 200, plane_states()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/sidebar-preferences/":
        return 200, sidebar_preferences()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/user-properties/":
        return 200, workspace_user_properties()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/home-preferences/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/recent-visits/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/quick-links/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/views/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/search/":
        return 200, empty_search_results()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/entity-search/":
        return 200, entity_search(query, user_context)

    identifier_issue_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/work-items/([A-Za-z]+)-(\d+)/",
        path,
    )
    if identifier_issue_match:
        project_identifier, sequence_id = identifier_issue_match.groups()
        issue = find_issue_by_identifier(root, state, project_identifier, sequence_id)
        return (200, issue) if issue else (404, {"detail": "Issue not found"})

    if path in {
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/",
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/details/",
    }:
        return 200, all_projects(state)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/project-stats/":
        return 200, [project_stats(state, project_info) for project_info in all_projects(state)]
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/user-favorite-projects/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/":
        return 200, project(state)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/members/":
        return 200, [project_membership(user_context=user_context), agent_project_membership()]
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/project-members/me/":
        return 200, project_membership(user_context=user_context)
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/states/":
        return 200, plane_states()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/user-properties/":
        return 200, project_user_properties()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issue-display-properties/":
        return 200, issue_display_properties()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/labels/":
        return 200, project_labels()
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/cycles/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/modules/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/views/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/favorite-pages/":
        return 200, []
    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/archived-pages/":
        return 200, [
            plane_page(page, root, PROJECT_ID)
            for page in state["wikiPages"]
            if page_project_id(page) == PROJECT_ID and page.get("status") == "Archived" and not page.get("deletedAt")
        ]

    if path in {
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issues/",
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issues-detail/",
        f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/work-items/",
    }:
        return 200, issues_response(root, state, query, PROJECT_ID)

    issue_meta_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issues/([^/]+)/meta/",
        path,
    )
    if issue_meta_match:
        issue = find_issue(root, state, issue_meta_match.group(1))
        if not issue:
            return 404, {"detail": "Issue not found"}
        return 200, {"sequence_id": issue["sequence_id"], "project_identifier": PROJECT_IDENTIFIER}

    issue_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/",
        path,
    )
    if issue_match:
        issue = find_issue(root, state, issue_match.group(1))
        return (200, issue) if issue else (404, {"detail": "Issue not found"})

    history_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/history/",
        path,
    )
    if history_match:
        issue_id = history_match.group(1)
        issue = find_issue(root, state, issue_id)
        if not issue:
            return 200, []
        activity_type = first_query_value(query, "activity_type") or ""
        if activity_type in {"issue-comment", "epic-comment"}:
            return 200, comments_as_history(root, issue_id, PROJECT_ID)
        return 200, issue_history(issue)

    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/":
        return 200, [
            plane_page(page, root, PROJECT_ID)
            for page in state["wikiPages"]
            if page_project_id(page) == PROJECT_ID and page.get("status") != "Archived" and not page.get("deletedAt")
        ]

    page_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/", path)
    if page_match:
        page = find_page(state, page_match.group(1))
        return (200, plane_page(page, root)) if page else (404, {"detail": "Page not found"})

    description_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/description/",
        path,
    )
    if description_match:
        page = find_page(state, description_match.group(1))
        return (200, page_description(page, root)) if page else (404, {"detail": "Page not found"})

    dynamic_issue_list_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|issues-detail|work-items)/?",
        path,
    )
    if dynamic_issue_list_match:
        project_id = dynamic_issue_list_match.group(1)
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        return 200, issues_response(root, state, query, project_id)

    dynamic_issue_meta_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/issues/([^/]+)/meta/?",
        path,
    )
    if dynamic_issue_meta_match:
        project_id, issue_id = dynamic_issue_meta_match.groups()
        project_info = find_project(state, project_id)
        if not project_info:
            return 404, {"detail": "Project not found"}
        issue = find_issue(root, state, issue_id, project_id)
        if not issue:
            return 404, {"detail": "Issue not found"}
        return 200, {"sequence_id": issue["sequence_id"], "project_identifier": project_info.get("identifier") or PROJECT_IDENTIFIER}

    dynamic_issue_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/?",
        path,
    )
    if dynamic_issue_match:
        project_id, issue_id = dynamic_issue_match.groups()
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        issue = find_issue(root, state, issue_id, project_id)
        return (200, issue) if issue else (404, {"detail": "Issue not found"})

    dynamic_history_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/history/?",
        path,
    )
    if dynamic_history_match:
        project_id, issue_id = dynamic_history_match.groups()
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        issue = find_issue(root, state, issue_id, project_id)
        if not issue:
            return 200, []
        activity_type = first_query_value(query, "activity_type") or ""
        if activity_type in {"issue-comment", "epic-comment"}:
            return 200, comments_as_history(root, issue_id, project_id)
        return 200, issue_history(issue)

    dynamic_pages_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(pages|archived-pages)/?",
        path,
    )
    if dynamic_pages_match:
        project_id, collection = dynamic_pages_match.groups()
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        want_archived = collection == "archived-pages"
        return 200, [
            plane_page(page, root, project_id)
            for page in state["wikiPages"]
            if page_project_id(page) == project_id
            and (page.get("status") == "Archived") == want_archived
            and not page.get("deletedAt")
        ]

    dynamic_page_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/([^/]+)/?", path)
    if dynamic_page_match:
        project_id, page_id = dynamic_page_match.groups()
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        page = find_page(state, page_id, project_id)
        return (200, plane_page(page, root, project_id)) if page else (404, {"detail": "Page not found"})

    dynamic_description_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/([^/]+)/description/?",
        path,
    )
    if dynamic_description_match:
        project_id, page_id = dynamic_description_match.groups()
        if not find_project(state, project_id):
            return 404, {"detail": "Project not found"}
        page = find_page(state, page_id, project_id)
        return (200, page_description(page, root)) if page else (404, {"detail": "Page not found"})

    if path.startswith(f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/"):
        return 200, []
    dynamic_project_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/", path)
    if dynamic_project_match:
        project_info = find_project(state, dynamic_project_match.group(1))
        return (200, project_info) if project_info else (404, {"detail": "Project not found"})
    dynamic_project_member_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:members|states|labels|cycles|modules|views|favorite-pages)/?",
        path,
    )
    if dynamic_project_member_match:
        project_id = dynamic_project_member_match.group(1)
        project_info = find_project(state, project_id)
        if not project_info:
            return 404, {"detail": "Project not found"}
        if path.endswith("/members/"):
            return 200, [project_membership(project_id, user_context=user_context), agent_project_membership(project_id)]
        if path.endswith("/states/"):
            return 200, plane_states(project_id)
        if path.endswith("/labels/"):
            return 200, project_labels(project_id)
        return 200, []
    dynamic_project_me_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/project-members/me/?", path
    )
    if dynamic_project_me_match:
        project_info = find_project(state, dynamic_project_me_match.group(1))
        return (200, project_membership(project_info["id"], user_context=user_context)) if project_info else (404, {"detail": "Project not found"})
    dynamic_project_props_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:user-properties|issue-display-properties)/?",
        path,
    )
    if dynamic_project_props_match:
        project_info = find_project(state, dynamic_project_props_match.group(1))
        if not project_info:
            return 404, {"detail": "Project not found"}
        if path.endswith("/user-properties/"):
            return 200, project_user_properties()
        return 200, issue_display_properties()
    if path.startswith(f"/api/workspaces/{WORKSPACE_SLUG}/"):
        return 200, []
    return None


def handle_plane_write(root: Path, method: str, path: str, payload: dict[str, Any], user_context: Any = None) -> tuple[int, object] | None:
    scope = plane_state_scope(user_context)
    asset_response = handle_asset_write(root, method, path, payload, tenant_scope=scope)
    if asset_response:
        return asset_response

    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/" and method == "POST":
        return 200, create_project(root, payload, scope=scope)

    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/issues/" and method == "POST":
        item = work_item_from_issue_payload(root, payload, PROJECT_ID, scope=scope)
        state = upsert_pilot_item(root, "workItems", item, scope=scope)
        issue = find_issue(root, state, item["id"], PROJECT_ID)
        maybe_prepare_assigned_agent_run(
            root,
            item["id"],
            {},
            issue,
            {"assignee_ids": item.get("assigneeIds") or []},
            scope=scope,
            project_id=PROJECT_ID,
        )
        return (200, issue) if issue else (404, {"detail": "Issue not found"})

    issue_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/(?:issues|work-items)/([^/]+)/",
        path,
    )
    if issue_match and method in {"PATCH", "PUT"}:
        issue_id = issue_match.group(1)
        current = find_work_item(load_pilot_state(root, scope=scope), issue_id) or {"id": issue_id}
        state = upsert_pilot_item(root, "workItems", work_item_from_issue_payload(root, {**current, **payload, "id": issue_id}, PROJECT_ID, scope=scope), scope=scope)
        updated = find_issue(root, state, issue_id, PROJECT_ID)
        maybe_prepare_assigned_agent_run(root, issue_id, current, updated, payload, scope=scope, project_id=PROJECT_ID)
        return (200, updated) if updated else (404, {"detail": "Issue not found"})

    if path == f"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/" and method == "POST":
        item = wiki_page_from_payload(root, payload, PROJECT_ID, scope=scope)
        state = upsert_pilot_item(root, "wikiPages", item, scope=scope)
        page = find_page(state, item["id"], PROJECT_ID)
        return (200, plane_page(page, root, PROJECT_ID)) if page else (404, {"detail": "Page not found"})

    archive_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/archive/",
        path,
    )
    if archive_match and method == "POST":
        page_id = archive_match.group(1)
        current = find_page(load_pilot_state(root, scope=scope), page_id)
        if not current:
            return 404, {"detail": "Page not found"}
        archived_at = utc_now()
        state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "status": "Archived", "archivedAt": archived_at}, scope=scope)
        page = find_page(state, page_id, PROJECT_ID)
        return (200, {"archived_at": page.get("archivedAt") or archived_at}) if page else (404, {"detail": "Page not found"})
    if archive_match and method == "DELETE":
        page_id = archive_match.group(1)
        current = find_page(load_pilot_state(root, scope=scope), page_id)
        if not current:
            return 404, {"detail": "Page not found"}
        state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "status": "Active", "archivedAt": ""}, scope=scope)
        page = find_page(state, page_id, PROJECT_ID)
        return (200, plane_page(page, root, PROJECT_ID)) if page else (404, {"detail": "Page not found"})

    page_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/", path)
    if page_match and method == "DELETE":
        page_id = page_match.group(1)
        current = find_page(load_pilot_state(root, scope=scope), page_id)
        if not current:
            return 404, {"detail": "Page not found"}
        state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "status": "Archived", "deletedAt": utc_now()}, scope=scope)
        page = find_page(state, page_id, PROJECT_ID)
        return (200, plane_page(page, root, PROJECT_ID)) if page else (404, {"detail": "Page not found"})
    if page_match and method in {"PATCH", "PUT"}:
        page_id = page_match.group(1)
        current = find_page(load_pilot_state(root, scope=scope), page_id) or {"id": page_id}
        state = upsert_pilot_item(root, "wikiPages", wiki_page_from_payload(root, {**current, **payload, "id": page_id}, PROJECT_ID, scope=scope), scope=scope)
        page = find_page(state, page_id, PROJECT_ID)
        return (200, plane_page(page, root, PROJECT_ID)) if page else (404, {"detail": "Page not found"})

    description_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/{PROJECT_ID}/pages/([^/]+)/description/",
        path,
    )
    if description_match and method in {"PATCH", "PUT"}:
        page_id = description_match.group(1)
        current = find_page(load_pilot_state(root, scope=scope), page_id) or {"id": page_id, "title": page_id}
        state = upsert_pilot_item(root, "wikiPages", wiki_page_from_payload(root, {**current, **payload, "id": page_id}, PROJECT_ID, scope=scope), scope=scope)
        page = find_page(state, page_id, PROJECT_ID)
        return (200, page_description(page, root)) if page else (404, {"detail": "Page not found"})

    dynamic_issue_create_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/?",
        path,
    )
    if dynamic_issue_create_match and method == "POST":
        project_id = dynamic_issue_create_match.group(1)
        if not find_project(load_pilot_state(root, scope=scope), project_id):
            return 404, {"detail": "Project not found"}
        item = work_item_from_issue_payload(root, payload, project_id, scope=scope)
        state = upsert_pilot_item(root, "workItems", item, scope=scope)
        issue = find_issue(root, state, item["id"], project_id)
        maybe_prepare_assigned_agent_run(
            root,
            item["id"],
            {},
            issue,
            {"assignee_ids": item.get("assigneeIds") or []},
            scope=scope,
            project_id=project_id,
        )
        return (200, issue) if issue else (404, {"detail": "Issue not found"})

    dynamic_issue_write_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/(?:issues|work-items)/([^/]+)/?",
        path,
    )
    if dynamic_issue_write_match and method in {"PATCH", "PUT"}:
        project_id, issue_id = dynamic_issue_write_match.groups()
        current_state = load_pilot_state(root, scope=scope)
        if not find_project(current_state, project_id):
            return 404, {"detail": "Project not found"}
        current = find_work_item(current_state, issue_id, project_id) or {"id": issue_id, "projectId": project_id}
        state = upsert_pilot_item(root, "workItems", work_item_from_issue_payload(root, {**current, **payload, "id": issue_id}, project_id, scope=scope), scope=scope)
        updated = find_issue(root, state, issue_id, project_id)
        maybe_prepare_assigned_agent_run(root, issue_id, current, updated, payload, scope=scope, project_id=project_id)
        return (200, updated) if updated else (404, {"detail": "Issue not found"})

    dynamic_page_create_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/?",
        path,
    )
    if dynamic_page_create_match and method == "POST":
        project_id = dynamic_page_create_match.group(1)
        if not find_project(load_pilot_state(root, scope=scope), project_id):
            return 404, {"detail": "Project not found"}
        item = wiki_page_from_payload(root, payload, project_id, scope=scope)
        state = upsert_pilot_item(root, "wikiPages", item, scope=scope)
        page = find_page(state, item["id"], project_id)
        return (200, plane_page(page, root, project_id)) if page else (404, {"detail": "Page not found"})

    dynamic_archive_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/([^/]+)/archive/?",
        path,
    )
    if dynamic_archive_match and method in {"POST", "DELETE"}:
        project_id, page_id = dynamic_archive_match.groups()
        current = find_page(load_pilot_state(root, scope=scope), page_id, project_id)
        if not current:
            return 404, {"detail": "Page not found"}
        if method == "POST":
            archived_at = utc_now()
            state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "projectId": project_id, "status": "Archived", "archivedAt": archived_at}, scope=scope)
            page = find_page(state, page_id, project_id)
            return (200, {"archived_at": page.get("archivedAt") or archived_at}) if page else (404, {"detail": "Page not found"})
        state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "projectId": project_id, "status": "Active", "archivedAt": ""}, scope=scope)
        page = find_page(state, page_id, project_id)
        return (200, plane_page(page, root, project_id)) if page else (404, {"detail": "Page not found"})

    dynamic_page_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/([^/]+)/?", path)
    if dynamic_page_match and method == "DELETE":
        project_id, page_id = dynamic_page_match.groups()
        current = find_page(load_pilot_state(root, scope=scope), page_id, project_id)
        if not current:
            return 404, {"detail": "Page not found"}
        state = upsert_pilot_item(root, "wikiPages", {**current, "id": page_id, "projectId": project_id, "status": "Archived", "deletedAt": utc_now()}, scope=scope)
        page = find_page(state, page_id, project_id)
        return (200, plane_page(page, root, project_id)) if page else (404, {"detail": "Page not found"})
    if dynamic_page_match and method in {"PATCH", "PUT"}:
        project_id, page_id = dynamic_page_match.groups()
        current = find_page(load_pilot_state(root, scope=scope), page_id, project_id) or {"id": page_id, "projectId": project_id}
        state = upsert_pilot_item(root, "wikiPages", wiki_page_from_payload(root, {**current, **payload, "id": page_id}, project_id, scope=scope), scope=scope)
        page = find_page(state, page_id, project_id)
        return (200, plane_page(page, root, project_id)) if page else (404, {"detail": "Page not found"})

    dynamic_description_match = re.fullmatch(
        rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/pages/([^/]+)/description/?",
        path,
    )
    if dynamic_description_match and method in {"PATCH", "PUT"}:
        project_id, page_id = dynamic_description_match.groups()
        current = find_page(load_pilot_state(root, scope=scope), page_id, project_id) or {"id": page_id, "projectId": project_id, "title": page_id}
        state = upsert_pilot_item(root, "wikiPages", wiki_page_from_payload(root, {**current, **payload, "id": page_id}, project_id, scope=scope), scope=scope)
        page = find_page(state, page_id, project_id)
        return (200, page_description(page, root)) if page else (404, {"detail": "Page not found"})

    if path.endswith("/user-properties/") and method in {"PATCH", "PUT", "POST"}:
        return 200, project_user_properties(payload)
    if path.endswith("/issue-display-properties/") and method in {"PATCH", "PUT", "POST"}:
        return 200, payload.get("properties") or payload or issue_display_properties()
    if path.endswith("/sidebar-preferences/") and method in {"PATCH", "PUT", "POST"}:
        return 200, sidebar_preferences()
    dynamic_project_write_match = re.fullmatch(rf"/api/workspaces/{WORKSPACE_SLUG}/projects/([^/]+)/", path)
    if dynamic_project_write_match and method in {"PATCH", "PUT"}:
        return 200, update_project(root, dynamic_project_write_match.group(1), payload, scope=scope)
    if path.startswith(f"/api/workspaces/{WORKSPACE_SLUG}/"):
        return 200, {}
    return None


def instance_info() -> dict[str, Any]:
    now = utc_now()
    return {
        "instance": {
            "id": "life-os-instance",
            "created_at": now,
            "updated_at": now,
            "instance_name": "Life OS Plane",
            "whitelist_emails": "",
            "instance_id": "life-os-local",
            "license_key": "",
            "current_version": "life-os-local",
            "latest_version": "life-os-local",
            "last_checked_at": now,
            "namespace": "life-os",
            "is_telemetry_enabled": False,
            "is_support_required": False,
            "is_activated": True,
            "is_setup_done": True,
            "is_signup_screen_visited": True,
            "user_count": 1,
            "is_verified": True,
            "created_by": USER_ID,
            "updated_by": USER_ID,
            "workspaces_exist": True,
        },
        "config": {
            "enable_signup": False,
            "is_workspace_creation_disabled": True,
            "is_google_enabled": False,
            "is_github_enabled": False,
            "is_gitlab_enabled": False,
            "is_gitea_enabled": False,
            "is_magic_login_enabled": False,
            "is_email_password_enabled": True,
            "github_app_name": None,
            "slack_client_id": None,
            "posthog_api_key": None,
            "posthog_host": None,
            "has_unsplash_configured": False,
            "has_llm_configured": True,
            "file_size_limit": 10_000_000,
            "is_smtp_configured": False,
            "app_base_url": "http://127.0.0.1:3000",
            "space_base_url": None,
            "admin_base_url": None,
            "is_self_managed": True,
        },
    }


def current_user_id(user_context: Any = None) -> str:
    return str(getattr(user_context, "user_id", "") or USER_ID)


def current_username(user_context: Any = None) -> str:
    return str(getattr(user_context, "username", "") or "alex")


def current_display_name(user_context: Any = None) -> str:
    return str(getattr(user_context, "display_name", "") or "Alex")


def current_email(user_context: Any = None) -> str:
    return f"{current_username(user_context)}@life-os.local"


def user(user_context: Any = None) -> dict[str, Any]:
    user_id = current_user_id(user_context)
    username = current_username(user_context)
    display_name = current_display_name(user_context)
    first_name = display_name.split(" ", 1)[0] if display_name else username
    return {
        "id": user_id,
        "avatar_url": "",
        "display_name": display_name,
        "email": current_email(user_context),
        "first_name": first_name,
        "last_name": "",
        "is_bot": False,
        "cover_image_url": None,
        "date_joined": "2026-06-03T00:00:00Z",
        "is_active": True,
        "is_email_verified": True,
        "is_password_autoset": False,
        "is_tour_completed": True,
        "mobile_number": None,
        "last_workspace_id": WORKSPACE_ID,
        "user_timezone": "Europe/Moscow",
        "username": username,
        "last_login_medium": "email",
        "theme": {"theme": "system", "primary": None, "background": None, "darkPalette": False},
    }


def user_profile(user_context: Any = None) -> dict[str, Any]:
    now = utc_now()
    user_id = current_user_id(user_context)
    return {
        "id": f"{user_id}-profile",
        "user": user_id,
        "role": "builder",
        "last_workspace_id": WORKSPACE_ID,
        "theme": {"theme": "system", "primary": None, "background": None, "darkPalette": False},
        "onboarding_step": {
            "profile_complete": True,
            "workspace_create": True,
            "workspace_invite": True,
            "workspace_join": True,
        },
        "is_onboarded": True,
        "is_tour_completed": True,
        "use_case": "personal operating system",
        "billing_address_country": "",
        "billing_address": "",
        "has_billing_address": False,
        "has_marketing_email_consent": False,
        "language": "en",
        "created_at": now,
        "updated_at": now,
        "start_of_the_week": 1,
    }


def user_settings(user_context: Any = None) -> dict[str, Any]:
    user_id = current_user_id(user_context)
    return {
        "id": f"{user_id}-settings",
        "email": current_email(user_context),
        "workspace": {
            "last_workspace_id": WORKSPACE_ID,
            "last_workspace_slug": WORKSPACE_SLUG,
            "last_workspace_name": "Life OS",
            "last_workspace_logo": "",
            "fallback_workspace_id": WORKSPACE_ID,
            "fallback_workspace_slug": WORKSPACE_SLUG,
            "invites": 0,
        },
    }


def workspace(user_context: Any = None) -> dict[str, Any]:
    now = utc_now()
    user_id = current_user_id(user_context)
    return {
        "id": WORKSPACE_ID,
        "owner": user(user_context),
        "created_at": now,
        "updated_at": now,
        "name": "Life OS",
        "url": "",
        "logo_url": None,
        "total_members": 2,
        "slug": WORKSPACE_SLUG,
        "created_by": user_id,
        "updated_by": user_id,
        "organization_size": "1",
        "total_projects": 1,
        "role": 20,
        "timezone": "Europe/Moscow",
    }


def workspace_member_me(user_context: Any = None) -> dict[str, Any]:
    now = utc_now()
    user_id = current_user_id(user_context)
    return {
        "company_role": None,
        "created_at": now,
        "created_by": user_id,
        "default_props": default_view_props(),
        "id": f"{user_id}-workspace-member",
        "member": user_id,
        "role": 20,
        "updated_at": now,
        "updated_by": user_id,
        "view_props": default_view_props(),
        "workspace": WORKSPACE_ID,
        "draft_issue_count": 0,
    }


def workspace_member(user_context: Any = None) -> dict[str, Any]:
    user_id = current_user_id(user_context)
    return {
        "id": f"{user_id}-workspace-member",
        "member": user_lite(user_context),
        "role": 20,
        "created_at": utc_now(),
        "display_name": current_display_name(user_context),
        "email": current_email(user_context),
        "is_active": True,
    }


def agent_workspace_member() -> dict[str, Any]:
    agent = agent_lite()
    return {
        "id": "life-os-agent-workspace-member",
        "member": agent,
        "role": 15,
        "created_at": utc_now(),
        "display_name": agent["display_name"],
        "email": agent["email"],
        "is_active": True,
    }


def project_membership(project_id: str = PROJECT_ID, user_context: Any = None) -> dict[str, Any]:
    user_id = current_user_id(user_context)
    return {
        "id": f"{project_id}-{user_id}-project-member",
        "member": user_id,
        "role": 20,
        "original_role": 20,
        "created_at": utc_now(),
    }


def agent_project_membership(project_id: str = PROJECT_ID) -> dict[str, Any]:
    return {
        "id": f"{project_id}-agent-project-member",
        "member": AGENT_USER_ID,
        "member_detail": agent_lite(),
        "role": 15,
        "original_role": 15,
        "created_at": utc_now(),
    }


def all_projects(state: dict[str, Any]) -> list[dict[str, Any]]:
    projects = [project(state)]
    for raw_project in state.get("createdProjects") or []:
        if not isinstance(raw_project, dict):
            continue
        project_id = clean_project_id(raw_project.get("id"))
        name = clean_project_text(raw_project.get("name"), 180)
        identifier = clean_project_identifier(raw_project.get("identifier"))
        if not project_id or not name or not identifier:
            continue
        projects.append(project(state, raw_project))
    return projects


def find_project(state: dict[str, Any], project_id: str) -> dict[str, Any] | None:
    for project_info in all_projects(state):
        if project_info["id"] == project_id:
            return project_info
    return None


def find_project_by_identifier(state: dict[str, Any], project_identifier: str) -> dict[str, Any] | None:
    normalized = clean_project_identifier(project_identifier)
    if not normalized:
        return None
    for project_info in all_projects(state):
        if clean_project_identifier(project_info.get("identifier")) == normalized:
            return project_info
    return None


def plane_state_scope(user_context: Any = None) -> str | None:
    tenant_id = str(getattr(user_context, "tenant_id", "") or "").strip()
    return tenant_id or None


def create_project(root: Path, payload: dict[str, Any], *, scope: str | None = None) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    created_projects = [item for item in list(state.get("createdProjects") or []) if isinstance(item, dict)]
    name = clean_project_text(payload.get("name"), 180) or "Untitled project"
    identifier = clean_project_identifier(payload.get("identifier")) or next_project_identifier(created_projects)
    project_id = next_project_id(identifier, created_projects)
    now = utc_now()
    record = {
        "id": project_id,
        "name": name,
        "identifier": identifier,
        "description": clean_project_text(payload.get("description"), 4000),
        "cover_image_url": clean_project_text(payload.get("cover_image_url"), 1000) or None,
        "cover_image": clean_project_text(payload.get("cover_image"), 1000) or None,
        "cover_image_asset": payload.get("cover_image_asset") or None,
        "logo_props": project_logo_props(payload.get("logo_props")),
        "createdAt": now,
        "updatedAt": now,
    }
    state["createdProjects"] = [record, *created_projects]
    saved_state = save_pilot_state(root, state, scope=scope)
    return project(saved_state, record)


def update_project(root: Path, project_id: str, payload: dict[str, Any], *, scope: str | None = None) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    if project_id == PROJECT_ID:
        base = state.get("project") if isinstance(state.get("project"), dict) else {}
        state["project"] = update_project_record(base, payload)
        saved_state = save_pilot_state(root, state, scope=scope)
        return project(saved_state)

    created_projects = [item for item in list(state.get("createdProjects") or []) if isinstance(item, dict)]
    for index, raw_project in enumerate(created_projects):
        if clean_project_id(raw_project.get("id")) != project_id:
            continue
        created_projects[index] = update_project_record(raw_project, payload)
        state["createdProjects"] = created_projects
        saved_state = save_pilot_state(root, state, scope=scope)
        return project(saved_state, created_projects[index])
    raise ValueError("project not found")


def update_project_record(current: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    updated = dict(current)
    for key, limit in {"name": 180, "description": 4000, "cover_image_url": 1000, "cover_image": 1000}.items():
        if key in payload:
            value = clean_project_text(payload.get(key), limit)
            updated[key] = value or None if key.startswith("cover_image") else value
    if "identifier" in payload:
        updated["identifier"] = clean_project_identifier(payload.get("identifier")) or updated.get("identifier") or PROJECT_IDENTIFIER
    if "logo_props" in payload:
        updated["logo_props"] = project_logo_props(payload.get("logo_props"))
    if "cover_image_asset" in payload:
        updated["cover_image_asset"] = payload.get("cover_image_asset") or None
    updated["updatedAt"] = now
    updated["createdAt"] = updated.get("createdAt") or now
    return updated


def project(state: dict[str, Any], record: dict[str, Any] | None = None) -> dict[str, Any]:
    now = utc_now()
    source = record if isinstance(record, dict) else state.get("project", {})
    if not isinstance(source, dict):
        source = {}
    project_id = clean_project_id(source.get("id")) or PROJECT_ID
    name = clean_project_text(source.get("name"), 180) or "Life OS Plane"
    identifier = clean_project_identifier(source.get("identifier")) or PROJECT_IDENTIFIER
    return {
        "id": project_id,
        "name": name,
        "identifier": identifier,
        "sort_order": 1000,
        "logo_props": project_logo_props(source.get("logo_props")),
        "member_role": 20,
        "archived_at": None,
        "workspace": WORKSPACE_ID,
        "cycle_view": False,
        "issue_views_view": True,
        "module_view": False,
        "page_view": True,
        "inbox_view": True,
        "network": 2,
        "created_at": now,
        "updated_at": source.get("updatedAt") or now,
        "created_by": USER_ID,
        "updated_by": USER_ID,
        "description": clean_project_text(source.get("description"), 4000),
        "cover_image_url": source.get("cover_image_url") or None,
        "cover_image": source.get("cover_image") or None,
        "cover_image_asset": source.get("cover_image_asset") or None,
        "is_favorite": True,
        "members": [USER_ID, AGENT_USER_ID],
        "timezone": "Europe/Moscow",
        "next_work_item_sequence": next_sequence(state),
        "default_state": "state-ready",
    }


def project_stats(state: dict[str, Any], project_info: dict[str, Any] | None = None) -> dict[str, Any]:
    project_id = (project_info or {}).get("id") or PROJECT_ID
    project_items = [item for item in state.get("workItems") or [] if item_project_id(item) == project_id]
    total = len(project_items)
    done = sum(1 for item in project_items if item.get("status") == "Done")
    return {"id": project_id, "total_issues": total, "completed_issues": done, "total_cycles": 0, "total_members": 2, "total_modules": 0}


def plane_states(project_id: str = PROJECT_ID) -> list[dict[str, Any]]:
    return [
        {
            "id": state["id"],
            "color": state["color"],
            "default": status == "Ready",
            "description": "",
            "group": state["group"],
            "name": state["name"],
            "project_id": project_id,
            "sequence": index,
            "workspace_id": WORKSPACE_ID,
            "order": index,
        }
        for index, (status, state) in enumerate(STATE_BY_STATUS.items())
    ]


def project_labels(project_id: str = PROJECT_ID) -> list[dict[str, Any]]:
    now = utc_now()
    return [
        {
            "id": label_id,
            "name": name,
            "color": color,
            "description": "Life OS feedback signal label",
            "project_id": project_id,
            "workspace_id": WORKSPACE_ID,
            "parent_id": None,
            "created_at": now,
            "updated_at": now,
            "created_by": USER_ID,
            "updated_by": USER_ID,
        }
        for label_id, name, color in FEEDBACK_LABELS
    ]


def clean_project_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()[:limit]


def clean_project_identifier(value: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9]", "", clean_project_text(value, 12)).upper()
    return text[:8]


def clean_project_id(value: Any) -> str:
    text = clean_project_text(value, 80).lower()
    text = re.sub(r"[^a-z0-9_-]+", "-", text).strip("-")
    if not text or text in {".", ".."}:
        return ""
    return text[:60]


def next_project_identifier(created_projects: list[dict[str, Any]]) -> str:
    used = {PROJECT_IDENTIFIER}
    used.update(clean_project_identifier(item.get("identifier")) for item in created_projects)
    for index in range(len(created_projects) + 2, len(created_projects) + 100):
        candidate = f"P{index}"
        if candidate not in used:
            return candidate
    return "P"


def next_project_id(identifier: str, created_projects: list[dict[str, Any]]) -> str:
    used = {PROJECT_ID}
    used.update(clean_project_id(item.get("id")) for item in created_projects)
    base = clean_project_id(f"project-{identifier.lower()}") or "project-local"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = clean_project_id(f"{base}-{suffix}")
        suffix += 1
    return candidate


def project_logo_props(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        in_use = value.get("in_use")
        emoji = value.get("emoji")
        icon = value.get("icon")
        if in_use in {"emoji", "icon"}:
            return {
                "in_use": in_use,
                "emoji": emoji if isinstance(emoji, dict) else None,
                "icon": icon if isinstance(icon, dict) else None,
            }
    return {"in_use": "emoji", "emoji": {"value": "🧠", "url": None}, "icon": None}


def issues_response(root: Path, state: dict[str, Any], query: dict[str, list[str]], project_id: str = PROJECT_ID) -> dict[str, Any]:
    issues = [plane_issue(item, root, project_id) for item in state.get("workItems") or [] if item_project_id(item) == project_id]
    group_by = first_query_value(query, "group_by")
    if group_by in {"state", "state_id"}:
        results: dict[str, Any] = {}
        for plane_state in plane_states(project_id):
            group_issues = [issue for issue in issues if issue["state_id"] == plane_state["id"]]
            results[plane_state["id"]] = {"results": group_issues, "total_results": len(group_issues)}
        response_results: Any = results
        grouped_by = "state"
    else:
        response_results = issues
        grouped_by = group_by or ""
    return {
        "grouped_by": grouped_by,
        "next_cursor": "",
        "prev_cursor": "",
        "next_page_results": False,
        "prev_page_results": False,
        "total_count": len(issues),
        "count": len(issues),
        "total_pages": 1,
        "extra_stats": None,
        "results": response_results,
        "total_results": len(issues),
    }


def plane_issue(item: dict[str, Any], root: Path | None = None, project_id: str | None = None) -> dict[str, Any]:
    issue_project_id = project_id or item_project_id(item)
    status = item.get("status") if item.get("status") in STATE_BY_STATUS else "Ready"
    state = STATE_BY_STATUS[status]
    sequence_id = sequence_from_id(str(item.get("id") or ""))
    issue_id = str(item.get("id") or f"LIFE-{sequence_id}")
    attachments = list_issue_attachments(root, issue_id) if root else []
    now = utc_now()
    return {
        "id": issue_id,
        "sequence_id": sequence_id,
        "name": item.get("title") or "Untitled work item",
        "sort_order": float(sequence_id or 1) * 1000,
        "state_id": state["id"],
        "priority": priority_to_plane(item.get("priority")),
        "label_ids": normalized_label_ids(item.get("labelIds") or item.get("label_ids") or []),
        "assignee_ids": list(item.get("assigneeIds") or []),
        "estimate_point": None,
        "sub_issues_count": 0,
        "attachment_count": len(attachments) if root else 0,
        "issue_attachments": [issue_attachment_payload(asset) for asset in attachments],
        "link_count": 0,
        "project_id": issue_project_id,
        "parent_id": None,
        "cycle_id": None,
        "module_ids": [],
        "type_id": None,
        "created_at": item.get("createdAt") or now,
        "updated_at": item.get("updatedAt") or now,
        "start_date": None,
        "target_date": None,
        "completed_at": now if status == "Done" else None,
        "archived_at": None,
        "created_by": USER_ID,
        "updated_by": USER_ID,
        "is_draft": False,
        "is_epic": False,
        "is_intake": False,
        "external_id": item.get("externalId") or item.get("id"),
        "external_source": "life_os_markdown",
        "description_html": issue_description_html(item),
        "is_subscribed": True,
        "state__group": state["group"],
    }


def plane_page(page: dict[str, Any], root: Path | None = None, project_id: str | None = None) -> dict[str, Any]:
    page_project = project_id or page_project_id(page)
    now = utc_now()
    return {
        "access": 0,
        "archived_at": None if page.get("status") != "Archived" else page.get("archivedAt") or page.get("updatedAt") or now,
        "color": "#3b82f6",
        "created_at": page.get("createdAt") or now,
        "created_by": USER_ID,
        "description_json": page_description_json(page, root),
        "description_html": page_description_html(page, root),
        "id": page.get("id"),
        "is_favorite": False,
        "is_locked": False,
        "label_ids": [],
        "name": page.get("title") or "Untitled page",
        "owned_by": USER_ID,
        "project_ids": [page_project],
        "updated_at": page.get("updatedAt") or now,
        "updated_by": USER_ID,
        "workspace": WORKSPACE_ID,
        "logo_props": {"in_use": "icon", "emoji": None, "icon": {"name": "FileText", "color": "#3b82f6"}},
        "deleted_at": page.get("deletedAt") or None,
        "external_id": page.get("sourcePath") or page.get("id"),
        "external_source": "life_os_markdown",
    }


def page_description(page: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    description_html = page_description_html(page, root)
    return {
        "description_binary": description_html,
        "description_html": description_html,
        "description_json": page_description_json(page, root),
    }


def page_description_html(page: dict[str, Any], root: Path | None = None) -> str:
    body_html = page.get("bodyHtml")
    if isinstance(body_html, str) and body_html.strip() and not is_empty_page_html(body_html):
        return body_html
    repaired_images = page_image_attachment_html(root, str(page.get("id") or ""))
    if repaired_images:
        return repaired_images
    if isinstance(body_html, str) and body_html.strip():
        return body_html
    return markdownish_to_html(str(page.get("body") or ""))


def page_description_json(page: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    body_json = page.get("bodyJson")
    if isinstance(body_json, dict) and body_json and not is_empty_page_json(body_json):
        return body_json
    repaired_images = page_image_attachment_json(root, str(page.get("id") or ""))
    if repaired_images:
        return repaired_images
    return body_json if isinstance(body_json, dict) and body_json else {**EMPTY_EDITOR_JSON}


def page_image_attachment_html(root: Path | None, page_id: str) -> str:
    image_assets = page_image_assets(root, page_id)
    if not image_assets:
        return ""
    blocks = []
    for asset in image_assets:
        asset_id = html.escape(str(asset.get("id") or ""), quote=True)
        alt = html.escape(str(asset.get("attributes", {}).get("name") or "image"), quote=True)
        blocks.append(
            f'<image-component id="life-os-recovered-{asset_id}" src="{asset_id}" alt="{alt}" '
            'width="35%" height="auto" aspectRatio="null" alignment="left" status="uploaded"></image-component>'
        )
    blocks.append('<p class="editor-paragraph-block"></p>')
    return "".join(blocks)


def page_image_attachment_json(root: Path | None, page_id: str) -> dict[str, Any] | None:
    image_assets = page_image_assets(root, page_id)
    if not image_assets:
        return None
    content: list[dict[str, Any]] = []
    for asset in image_assets:
        asset_id = str(asset.get("id") or "")
        content.append(
            {
                "type": "imageComponent",
                "attrs": {
                    "id": f"life-os-recovered-{asset_id}",
                    "src": asset_id,
                    "alt": str(asset.get("attributes", {}).get("name") or "image"),
                    "title": None,
                    "width": "35%",
                    "height": "auto",
                    "aspectRatio": None,
                    "alignment": "left",
                    "status": "uploaded",
                },
            }
        )
    content.append({"type": "paragraph", "attrs": {"id": None, "textAlign": None}})
    return {"type": "doc", "content": content}


def page_image_assets(root: Path | None, page_id: str) -> list[dict[str, Any]]:
    if not root or not page_id:
        return []
    return [
        asset
        for asset in list_page_assets(root, page_id)
        if str(asset.get("attributes", {}).get("type") or "").lower().startswith("image/")
    ]


def is_empty_page_html(value: str) -> bool:
    without_images = re.sub(r"<(?:image-component|img)\b[^>]*(?:/>|></image-component>|>)", "", value, flags=re.IGNORECASE)
    return html_to_text(without_images) == ""


def is_empty_page_json(value: dict[str, Any]) -> bool:
    content = value.get("content")
    if not isinstance(content, list):
        return True
    for node in content:
        if not isinstance(node, dict):
            continue
        node_type = node.get("type")
        if node_type in {"image", "imageComponent"}:
            return False
        if node_type == "text" and str(node.get("text") or "").strip():
            return False
        nested = node.get("content")
        if isinstance(nested, list) and any(isinstance(child, dict) and str(child.get("text") or "").strip() for child in nested):
            return False
    return True


def project_user_properties(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    base = {
        "rich_filters": {},
        "display_filters": {
            "layout": "kanban",
            "group_by": "state",
            "sub_group_by": None,
            "order_by": "sort_order",
            "show_empty_groups": True,
            "sub_issue": True,
        },
        "display_properties": issue_display_properties(),
        "sort_order": 1000,
        "preferences": {
            "pages": {"block_display": False},
            "navigation": {"default_tab": "issues", "hide_in_more_menu": []},
        },
    }
    if extra:
        base.update(extra)
    return base


def workspace_user_properties() -> dict[str, Any]:
    return {
        "rich_filters": {},
        "display_filters": {"layout": "kanban", "group_by": "state", "order_by": "sort_order"},
        "display_properties": issue_display_properties(),
        "navigation_project_limit": 0,
        "navigation_control_preference": "ACCORDION",
    }


def issue_display_properties() -> dict[str, bool]:
    return {
        "assignee": True,
        "start_date": False,
        "due_date": True,
        "labels": True,
        "key": True,
        "priority": True,
        "state": True,
        "sub_issue_count": True,
        "link": True,
        "attachment_count": True,
        "estimate": False,
        "created_on": False,
        "updated_on": True,
        "modules": False,
        "cycle": False,
        "issue_type": False,
    }


def sidebar_preferences() -> dict[str, dict[str, Any]]:
    return {
        "projects": {"is_pinned": True, "sort_order": 0},
        "views": {"is_pinned": True, "sort_order": 1},
        "pages": {"is_pinned": True, "sort_order": 2},
        "inbox": {"is_pinned": True, "sort_order": 3},
        "your_work": {"is_pinned": True, "sort_order": 4},
        "drafts": {"is_pinned": True, "sort_order": 5},
        "stickies": {"is_pinned": False, "sort_order": 6},
    }


def default_view_props() -> dict[str, Any]:
    return {
        "display_filters": {"layout": "kanban", "group_by": "state", "order_by": "sort_order"},
        "display_properties": issue_display_properties(),
        "filters": {},
    }


def empty_search_results() -> dict[str, Any]:
    return {
        "results": {
            "workspace": [],
            "project": [],
            "issue": [],
            "cycle": [],
            "module": [],
            "issue_view": [],
            "page": [],
        }
    }


def entity_search(query: dict[str, list[str]], user_context: Any = None) -> dict[str, Any]:
    requested_types = {
        part.strip()
        for value in query.get("query_type", ["user_mention"])
        for part in value.split(",")
        if part.strip()
    }
    search = (first_query_value(query, "query") or "").strip().lower()
    response: dict[str, Any] = {}
    if not requested_types or "user_mention" in requested_types:
        candidates = [
            {
                "member__avatar_url": "",
                "member__display_name": current_display_name(user_context),
                "member__id": current_user_id(user_context),
            },
            {
                "member__avatar_url": "",
                "member__display_name": "Life OS Agent",
                "member__id": AGENT_USER_ID,
            },
        ]
        response["user_mention"] = [
            candidate
            for candidate in candidates
            if not search or search in str(candidate["member__display_name"]).lower()
        ]
    return response


def user_lite(user_context: Any = None) -> dict[str, Any]:
    username = current_username(user_context)
    display_name = current_display_name(user_context)
    first_name = display_name.split(" ", 1)[0] if display_name else username
    return {
        "id": current_user_id(user_context),
        "avatar_url": "",
        "display_name": display_name,
        "email": current_email(user_context),
        "first_name": first_name,
        "last_name": "",
        "is_bot": False,
    }


def item_project_id(item: dict[str, Any]) -> str:
    return clean_project_id(item.get("projectId") or item.get("project_id")) or PROJECT_ID


def page_project_id(page: dict[str, Any]) -> str:
    return clean_project_id(page.get("projectId") or page.get("project_id")) or PROJECT_ID


def find_work_item(state: dict[str, Any], issue_id: str, project_id: str | None = None) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in state.get("workItems") or []
            if item.get("id") == issue_id and (project_id is None or item_project_id(item) == project_id)
        ),
        None,
    )


def find_work_item_by_project_sequence(state: dict[str, Any], project_id: str, sequence_id: str) -> dict[str, Any] | None:
    expected_sequence = sequence_from_id(str(sequence_id))
    return next(
        (
            item
            for item in state.get("workItems") or []
            if item_project_id(item) == project_id and sequence_from_id(str(item.get("id") or "")) == expected_sequence
        ),
        None,
    )


def find_issue(root: Path, state: dict[str, Any], issue_id: str, project_id: str | None = None) -> dict[str, Any] | None:
    item = find_work_item(state, issue_id, project_id)
    return plane_issue(item, root, project_id) if item else None


def find_issue_by_identifier(root: Path, state: dict[str, Any], project_identifier: str, sequence_id: str) -> dict[str, Any] | None:
    project_info = find_project_by_identifier(state, project_identifier)
    if not project_info:
        return None
    project_id = str(project_info.get("id") or "")
    item = find_work_item_by_project_sequence(state, project_id, sequence_id)
    return plane_issue(item, root, project_id) if item else None


def find_page(state: dict[str, Any], page_id: str, project_id: str | None = None) -> dict[str, Any] | None:
    return next(
        (
            page
            for page in state.get("wikiPages") or []
            if page.get("id") == page_id and (project_id is None or page_project_id(page) == project_id)
        ),
        None,
    )


def work_item_from_issue_payload(
    root: Path,
    payload: dict[str, Any],
    project_id: str = PROJECT_ID,
    *,
    scope: str | None = None,
) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    title = str(payload.get("name") or payload.get("title") or "New work item")
    issue_id = str(payload.get("id") or next_work_item_id(state))
    current = find_work_item(state, issue_id, project_id) or {}
    description_source = first_string(payload, "description_html", "description")
    description = (
        strip_generated_issue_sections(html_to_text(description_source))
        if description_source is not None
        else str(current.get("description") or "")
    )
    return {
        "id": issue_id,
        "projectId": project_id,
        "title": title,
        "status": status_from_issue_payload(payload),
        "priority": priority_from_plane(payload.get("priority")),
        "provider": payload.get("provider") or current.get("provider") or "codex_cli",
        "assigneeIds": normalized_assignee_ids(payload.get("assignee_ids", current.get("assigneeIds") or [])),
        "labelIds": normalized_label_ids(payload.get("label_ids", payload.get("labelIds", current.get("labelIds") or []))),
        "externalId": payload.get("external_id") or current.get("externalId") or issue_id.lower().replace("-", "_"),
        "contextQuery": payload.get("contextQuery") or current.get("contextQuery") or title,
        "description": description,
        "acceptance": current.get("acceptance") or "",
        "linkedWikiPageId": current.get("linkedWikiPageId") or "",
    }


def maybe_prepare_assigned_agent_run(
    root: Path,
    issue_id: str,
    previous_item: dict[str, Any],
    updated_issue: dict[str, Any] | None,
    payload: dict[str, Any],
    *,
    scope: str | None = None,
    project_id: str = PROJECT_ID,
) -> None:
    if updated_issue is None or "assignee_ids" not in payload:
        return
    previous_assignees = set(normalized_assignee_ids(previous_item.get("assigneeIds") or []))
    next_assignees = set(normalized_assignee_ids(payload.get("assignee_ids") or []))
    if AGENT_USER_ID not in next_assignees or AGENT_USER_ID in previous_assignees:
        return

    from .agent_bridge import issue_agent_preflight

    title = str(updated_issue.get("name") or issue_id)
    description = strip_generated_issue_sections(html_to_text(str(updated_issue.get("description_html") or "")))
    issue_agent_preflight(
        root,
        {
            "issue_id": issue_id,
            "tenant_id": scope or "",
            "project_id": project_id,
            "provider": str(previous_item.get("provider") or "codex_cli"),
            "sandbox": "workspace-write",
            "context_query": "\n\n".join([title, description]).strip() or title,
            "extra_instructions": (
                "Created from the native Plane assignee flow. "
                "Select relevant Life OS skills and context, then wait for Alex to click Run Codex before execution."
            ),
        },
    )


def wiki_page_from_payload(
    root: Path,
    payload: dict[str, Any],
    project_id: str = PROJECT_ID,
    *,
    scope: str | None = None,
) -> dict[str, Any]:
    state = load_pilot_state(root, scope=scope)
    page_id = str(payload.get("id") or next_page_id(state))
    current = find_page(state, page_id, project_id) or {}
    html_source = first_string(payload, "description_html", "bodyHtml")
    if html_source is None:
        html_source = str(
            payload.get("description_binary")
            or current.get("bodyHtml")
            or markdownish_to_html(str(payload.get("body") or current.get("body") or ""))
        )
    body_json = payload.get("description_json")
    if not isinstance(body_json, dict):
        body_json = current.get("bodyJson") if isinstance(current.get("bodyJson"), dict) else {**EMPTY_EDITOR_JSON}
    return {
        "id": page_id,
        "projectId": project_id,
        "title": str(payload.get("name") or payload.get("title") or current.get("title") or "New page"),
        "status": str(payload.get("status") or current.get("status") or "Draft"),
        "sourcePath": str(payload.get("external_id") or current.get("sourcePath") or f"projects/life-os/wiki/{page_id}.md"),
        "body": html_to_text(html_source) or html_to_text(str(payload.get("body") or current.get("body") or "")),
        "bodyHtml": html_source,
        "bodyJson": body_json,
    }


def status_from_issue_payload(payload: dict[str, Any]) -> str:
    state_id = payload.get("state_id")
    if state_id in STATUS_BY_STATE_ID:
        return STATUS_BY_STATE_ID[str(state_id)]
    status = payload.get("status")
    return str(status) if status in STATE_BY_STATUS else "Ready"


def priority_to_plane(priority: Any) -> str:
    value = str(priority or "medium").lower()
    return value if value in {"urgent", "high", "medium", "low", "none"} else "medium"


def priority_from_plane(priority: Any) -> str:
    value = str(priority or "medium").lower()
    return {"urgent": "High", "high": "High", "medium": "Medium", "low": "Low", "none": "Low"}.get(value, "Medium")


def normalized_assignee_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    normalized: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text in {USER_ID, AGENT_USER_ID} and text not in normalized:
            normalized.append(text)
    return normalized


def normalized_label_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    normalized: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text in FEEDBACK_LABEL_IDS and text not in normalized:
            normalized.append(text)
    return normalized


def issue_description_html(item: dict[str, Any]) -> str:
    parts = []
    if item.get("description"):
        parts.append(markdownish_to_html(item["description"]))
    if item.get("acceptance"):
        parts.append(f"<p><strong>Acceptance:</strong> {html.escape(str(item['acceptance']))}</p>")
    if item.get("contextQuery"):
        parts.append(f"<p><strong>Context query:</strong> {html.escape(str(item['contextQuery']))}</p>")
    return "".join(parts)


def issue_history(issue: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not issue:
        return []
    return [
        {
            "id": f"activity-{issue['id']}",
            "issue": issue["id"],
            "actor": USER_ID,
            "actor_detail": user_lite(),
            "verb": "created",
            "field": "issue",
            "old_value": "",
            "new_value": issue["name"],
            "comment": "",
            "created_at": issue["created_at"],
            "updated_at": issue["updated_at"],
        }
    ]


def markdownish_to_html(text: str) -> str:
    escaped = html.escape(text.strip())
    if not escaped:
        return ""
    paragraphs = [part.strip() for part in escaped.split("\n\n") if part.strip()]
    return "".join(f"<p>{paragraph.replace(chr(10), '<br />')}</p>" for paragraph in paragraphs)


def html_to_text(text: str) -> str:
    spaced = re.sub(r"(?i)<br\s*/?>", "\n", text)
    spaced = re.sub(r"(?i)</(?:p|div|li|h[1-6]|blockquote)>", "\n", spaced)
    stripped = re.sub(r"<[^>]+>", "", spaced)
    unescaped = html.unescape(stripped)
    compact = re.sub(r"[ \t]+\n", "\n", unescaped)
    compact = re.sub(r"\n{3,}", "\n\n", compact)
    return compact.strip()


def strip_generated_issue_sections(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if line.strip().startswith(("Acceptance:", "Context query:")):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def first_string(payload: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in payload and payload[key] is not None:
            return str(payload[key])
    return None


def sequence_from_id(issue_id: str) -> int:
    match = re.search(r"(\d+)$", issue_id)
    return int(match.group(1)) if match else 1


def next_work_item_id(state: dict[str, Any]) -> str:
    sequence = next_sequence(state)
    return f"LIFE-{sequence}"


def next_page_id(state: dict[str, Any]) -> str:
    values = [sequence_from_id(str(page.get("id") or "")) for page in state.get("wikiPages") or []]
    return f"WIKI-{max(values or [0]) + 1}"


def next_sequence(state: dict[str, Any]) -> int:
    values = [sequence_from_id(str(item.get("id") or "")) for item in state.get("workItems") or []]
    return max(values or [0]) + 1


def first_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
