"""Small auth boundary for local-first tenant isolation.

This is intentionally an adapter: local dev users are useful for laptop smoke
tests, while production can replace this module's token validation with OIDC.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Any


TENANT_SCOPED_PATHS = {
    "/api/life-os/tenants/bootstrap",
    "/api/life-os/knowledge/projects/upsert",
    "/api/life-os/knowledge/profile/upsert",
    "/api/life-os/knowledge/project-files/ingest",
    "/api/life-os/knowledge/context-preview",
    "/api/life-os/agent-context/preview",
    "/api/life-os/agent-runs/preflight",
    "/api/life-os/agent-runs/start",
    "/api/life-os/agent-runs/cancel",
    "/api/life-os/agent-runs/retry",
    "/api/life-os/wiki-agent/ask",
    "/api/life-os/chat/message",
    "/api/life-os/chat/start",
    "/api/life-os/git/status",
    "/api/life-os/git/commit",
}


class AuthError(ValueError):
    def __init__(self, message: str, *, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    username: str
    display_name: str
    tenant_id: str
    role: str = "owner"


def auth_required() -> bool:
    return str(os.environ.get("LIFE_OS_AUTH_REQUIRED") or "").strip().lower() in {"1", "true", "yes", "on"}


def auth_status_payload() -> dict[str, Any]:
    users = configured_dev_users()
    return {
        "ok": True,
        "auth_required": auth_required(),
        "provider": "dev_token" if users else "disabled",
        "dev_users": [
            {
                "username": user.username,
                "display_name": user.display_name,
                "tenant_id": user.tenant_id,
                "role": user.role,
            }
            for user in users.values()
        ],
        "production_note": "Replace dev_token with OIDC/Keycloak before public multi-user deployment.",
    }


def login_dev_user(payload: dict[str, Any]) -> dict[str, Any]:
    username = normalize_username(payload.get("username") or payload.get("email"))
    password = str(payload.get("password") or "")
    users = configured_dev_users()
    user = users.get(username)
    expected_password = dev_password_for(username)
    if not user or not expected_password or not hmac.compare_digest(password, expected_password):
        raise AuthError("invalid username or password", status=401)
    token = create_session_token(user)
    return {
        "ok": True,
        "access_token": token,
        "token_type": "Bearer",
        "user": {
            "id": user.user_id,
            "username": user.username,
            "display_name": user.display_name,
            "tenant_id": user.tenant_id,
            "role": user.role,
        },
    }


def user_from_authorization_header(header: str) -> AuthUser:
    scheme, _, token = str(header or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthError("missing bearer token", status=401)
    return parse_session_token(token)


def apply_auth_context(path: str, payload: dict[str, Any], authorization_header: str) -> dict[str, Any]:
    if path not in TENANT_SCOPED_PATHS:
        return payload
    if not authorization_header and not auth_required():
        return payload
    user = user_from_authorization_header(authorization_header)
    requested_tenant = str(payload.get("tenant_id") or "").strip()
    if requested_tenant and requested_tenant != user.tenant_id:
        raise AuthError("tenant mismatch", status=403)
    scoped = {**payload, "tenant_id": user.tenant_id}
    scoped.setdefault("user_id", user.user_id)
    return scoped


def tenant_from_query(path: str, tenant_id: str, authorization_header: str) -> str:
    if not path.startswith("/api/life-os/knowledge/project-files/"):
        return tenant_id
    if not authorization_header and not auth_required():
        return tenant_id
    user = user_from_authorization_header(authorization_header)
    if tenant_id and tenant_id != user.tenant_id:
        raise AuthError("tenant mismatch", status=403)
    return user.tenant_id


def configured_dev_users() -> dict[str, AuthUser]:
    raw = str(os.environ.get("LIFE_OS_DEV_USERS") or "").strip()
    if raw:
        users: dict[str, AuthUser] = {}
        for record in raw.split(";"):
            username, display_name, tenant_id, role = parse_dev_user_record(record)
            users[username] = AuthUser(
                user_id=username,
                username=username,
                display_name=display_name,
                tenant_id=tenant_id,
                role=role,
            )
        return users
    if not os.environ.get("LIFE_OS_DEV_PASSWORD"):
        return {}
    return {
        "alex": AuthUser(user_id="alex", username="alex", display_name="Alex", tenant_id="tenant-alex"),
        "pauline": AuthUser(user_id="pauline", username="pauline", display_name="Pauline", tenant_id="tenant-pauline"),
    }


def parse_dev_user_record(record: str) -> tuple[str, str, str, str]:
    parts = [part.strip() for part in record.split(":")]
    if len(parts) < 3:
        raise ValueError("LIFE_OS_DEV_USERS records must be username:display_name:tenant_id[:role]")
    username = normalize_username(parts[0])
    display_name = parts[1] or username
    tenant_id = safe_id(parts[2], field="tenant_id")
    role = safe_id(parts[3], field="role") if len(parts) > 3 and parts[3] else "owner"
    return username, display_name, tenant_id, role


def dev_password_for(username: str) -> str:
    specific = os.environ.get(f"LIFE_OS_DEV_PASSWORD_{normalize_username(username).upper()}")
    return str(specific or os.environ.get("LIFE_OS_DEV_PASSWORD") or "")


def create_session_token(user: AuthUser, *, ttl_seconds: int = 60 * 60 * 24 * 7) -> str:
    now = int(time.time())
    payload = {
        "sub": user.user_id,
        "username": user.username,
        "display_name": user.display_name,
        "tenant_id": user.tenant_id,
        "role": user.role,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    body = b64_json(payload)
    signature = sign(body)
    return f"{body}.{signature}"


def parse_session_token(token: str) -> AuthUser:
    body, dot, signature = token.partition(".")
    if not dot or not body or not signature:
        raise AuthError("invalid token", status=401)
    expected = sign(body)
    if not hmac.compare_digest(signature, expected):
        raise AuthError("invalid token signature", status=401)
    try:
        payload = json.loads(b64_decode(body).decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError("invalid token payload", status=401) from exc
    if int(payload.get("exp") or 0) < int(time.time()):
        raise AuthError("token expired", status=401)
    return AuthUser(
        user_id=safe_id(payload.get("sub"), field="user_id"),
        username=normalize_username(payload.get("username")),
        display_name=str(payload.get("display_name") or payload.get("username") or ""),
        tenant_id=safe_id(payload.get("tenant_id"), field="tenant_id"),
        role=safe_id(payload.get("role") or "owner", field="role"),
    )


def b64_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + padding).encode("ascii"))


def sign(body: str) -> str:
    secret = session_secret()
    digest = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def session_secret() -> str:
    secret = str(os.environ.get("LIFE_OS_SESSION_SECRET") or "").strip()
    if secret:
        return secret
    if os.environ.get("LIFE_OS_DEV_PASSWORD"):
        return "life-os-local-dev-session-secret"
    raise AuthError("LIFE_OS_SESSION_SECRET is required", status=500)


def normalize_username(value: object) -> str:
    return safe_id(value, field="username").lower()


def safe_id(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if not text or not all(char.isalnum() or char in {"-", "_"} for char in text):
        raise ValueError(f"invalid {field}")
    return text
