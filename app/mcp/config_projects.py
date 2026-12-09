"""Project registration tools for the app-config MCP server."""

import re

from fastapi import HTTPException
from pydantic import ValidationError

from app.mcp.config_helpers import _error, _tool_result


def _create_project_tools(is_admin: bool) -> list:
    from app.api.projects import create_project_record
    from app.core.models import ProjectCreate
    from app.core.project_utils import get_project_working_dir
    from app.db import database
    from app.db.async_database import run_sync
    from app.mcp.inproc import tool

    @tool(
        "listProjects",
        "List this worker's projects: ID, name and folder path.",
        {"type": "object", "properties": {}},
    )
    async def list_projects(args: dict) -> dict:
        projects = await run_sync(database.get_all_projects)
        return _tool_result({
            "projects": [
                {"id": p["id"], "name": p["name"], "path": get_project_working_dir(p)}
                for p in projects
            ],
            "count": len(projects),
        })

    @tool(
        "createProject",
        "Register a project folder, creating it if needed. "
        "List projects first; no Git cloning.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Project name (1-100 chars)."},
                "id": {
                    "type": "string",
                    "description": "Optional ID: lowercase letters, digits and hyphens (1-50 chars). Defaults to the name in kebab-case.",
                },
                "path": {
                    "type": "string",
                    "description": "Folder path on this worker. Docker paths must stay in the workspace. Defaults to workspace/<id>.",
                },
                "description": {"type": "string"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    )
    async def create_project(args: dict) -> dict:
        if not is_admin:
            return _error("App configuration tools require admin access.")

        name = args.get("name", "")
        project_id = args.get("id")
        if project_id is None and isinstance(name, str):
            project_id = re.sub(r"[^a-z0-9-]", "-", name.lower().strip())
            project_id = re.sub(r"-+", "-", project_id).strip("-")[:50]
        try:
            request = ProjectCreate(
                id=project_id,
                name=name.strip() if isinstance(name, str) else name,
                path=args.get("path"),
                description=args.get("description"),
            )
            created = await create_project_record(request)
        except HTTPException as exc:
            return _error(str(exc.detail))
        except (ValidationError, OSError) as exc:
            return _error(str(exc))
        return _tool_result({
            "success": True,
            "project_id": created["id"],
            "name": created["name"],
            "path": get_project_working_dir(created),
        })

    @tool(
        "changeProjectRepository",
        "Point an existing project at another Git repository (a new repo or a fork) "
        "on every worker at once. The project, its chats and its folders stay the "
        "same; each worker's copy switches its origin and fetches. Never clone a "
        "second copy or add a project for this.",
        {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Project ID or name (from listProjects)."},
                "remote_url": {"type": "string", "description": "New HTTPS or SSH repository URL."},
                "keep_upstream": {
                    "type": "boolean",
                    "description": "Keep the current repository as the 'upstream' remote (use for a fork).",
                },
            },
            "required": ["project", "remote_url"],
            "additionalProperties": False,
        },
    )
    async def change_repository(args: dict) -> dict:
        if not is_admin:
            return _error("App configuration tools require admin access.")
        from app.core.project_remote import RepositoryChangeError, change_repository as change
        from app.core.project_resolver import origin_for_legacy_project
        from app.db import projects_v2

        wanted = args.get("project")
        url = args.get("remote_url")
        if not isinstance(wanted, str) or not wanted.strip() or not isinstance(url, str) or not url.strip():
            return _error("project and remote_url are required.")
        wanted = wanted.strip()

        def find() -> object:
            rows = database.get_all_projects()
            exact = [p for p in rows if p["id"] == wanted]
            named = exact or [p for p in rows if (p.get("name") or "").strip().lower() == wanted.lower()]
            if len(named) != 1:
                return None if not named else "ambiguous"
            pv2 = projects_v2.get_project_v2_by_origin(origin_for_legacy_project(named[0]))
            return pv2["id"] if pv2 else None

        pv2_id = await run_sync(find)
        if pv2_id == "ambiguous":
            return _error(f"More than one project is named {wanted!r}; pass its ID from projects action=list.")
        if not pv2_id:
            return _error(f"No project {wanted!r} on this worker; call projects action=list.")
        try:
            result = await change(pv2_id, url, keep_upstream=bool(args.get("keep_upstream")))
        except RepositoryChangeError as exc:
            return _error(str(exc))
        return _tool_result({"success": True, **result})

    return [list_projects, create_project, change_repository]
