# Life OS Core

Small file-backed backend for the next Life OS direction.

This app is intentionally separate from the old UI playground. It reads the
existing Markdown repository, produces a dry-run migration manifest for the new
brain map, previews context selection, and exposes provider launch previews for
Codex and Claude Code without executing either provider.

## Tenant Knowledge Slice

The backend also has a file-backed production contract for tenant-scoped
knowledge. It is still local storage, but the API shape is multi-tenant:

- `POST /api/life-os/tenants/bootstrap` creates a tenant, user, profile, and
  optional first project.
- `POST /api/life-os/knowledge/projects/upsert` creates or updates a project
  inside one tenant.
- `POST /api/life-os/knowledge/profile/upsert` updates tenant-private profile
  context.
- `POST /api/life-os/knowledge/project-files/ingest` stores a project-scoped
  file and creates extracted context when possible.
- `POST /api/life-os/knowledge/context-preview` returns the profile, project,
  and attached context visible to agents for that tenant/project.

Plane UI attachments are only the user action. Life OS attachments become agent
context only after this backend stores them with `tenant_id`, `project_id`,
provenance, extraction status, and a safe scoped path.

## Run

```bash
python3 apps/life-os-core/run_backend.py --port 8765
```

Open:

```text
http://127.0.0.1:8765/
```

## Checks

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s apps/life-os-core/tests
PYTHONDONTWRITEBYTECODE=1 python3 scripts/validate_brain.py
```
