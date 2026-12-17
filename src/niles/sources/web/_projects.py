# SPDX-License-Identifier: AGPL-3.0-only
"""Project routes: overview, detail, create/update/archive (Phase B)."""

from typing import Annotated

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse

from ._core import (
    _ensure_csrf_cookie,
    _mutation_response,
    _require_auth_and_csrf,
    _require_auth_page,
    _workspace_context,
    router,
    templates,
)
from ._deps import SessionDep, Projects, WorkspaceDep


def _validate_project(name: str, instructions: str) -> Response | None:
    if not name.strip():
        return PlainTextResponse("Bitte einen Projektnamen eingeben.", 400)
    if len(name) > 120 or len(instructions) > 4000:
        return PlainTextResponse("Name oder Projektanweisungen zu lang.", 400)
    return None


@router.get("/projects", response_class=HTMLResponse)
async def projects_page(request: Request, auth: SessionDep, workspace: WorkspaceDep) -> Response:
    """Project overview: the user's projects with chat counts."""
    user, error = await _require_auth_page(request, auth)
    if error:
        return error
    assert user is not None

    context = await _workspace_context(workspace, user)
    response = templates.TemplateResponse(
        request,
        "projects.html",
        {**context, "active_page": "projects"},
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_detail_page(request: Request, auth: SessionDep, project_id: str, workspace: WorkspaceDep) -> Response:
    """Project detail: custom instructions + the chats inside the project."""
    user, error = await _require_auth_page(request, auth)
    if error:
        return error
    assert user is not None

    context = await _workspace_context(workspace, user, project_id=project_id)
    if context["project"] is None:
        return HTMLResponse(
            '<html lang="de"><main><h1>Projekt nicht gefunden.</h1><a href="/ui/projects">Alle Projekte</a></main></html>',
            404,
        )
    response = templates.TemplateResponse(
        request,
        "project_detail.html",
        {**context, "active_page": "projects", "chats": context["groups"][project_id]},
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.post("/api/projects", response_class=HTMLResponse)
async def project_create(
    request: Request,
    auth: SessionDep,
    projects: Projects,
    name: Annotated[str, Form()] = "",
    instructions: Annotated[str, Form()] = "",
) -> Response:
    """Create a project and open its detail page."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if invalid := _validate_project(name, instructions):
        return invalid

    project_id = await projects.create(user["uid"], name, instructions)
    return _mutation_response(request, f"/ui/projects/{project_id}", **{"X-Project-ID": project_id})


@router.patch("/api/projects/{project_id}", response_class=HTMLResponse)
async def project_update(
    request: Request,
    auth: SessionDep,
    project_id: str,
    projects: Projects,
    name: Annotated[str, Form()] = "",
    instructions: Annotated[str, Form()] = "",
) -> Response:
    """Update a project's name + custom instructions."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if invalid := _validate_project(name, instructions):
        return invalid

    updated = await projects.update(user["uid"], project_id, name, instructions)
    if not updated:
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    return _mutation_response(request, f"/ui/projects/{project_id}")


@router.post("/api/projects/{project_id}/pin")
async def project_pin(
    request: Request, auth: SessionDep, project_id: str, projects: Projects, pinned: Annotated[str, Form()] = ""
) -> Response:
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None
    if pinned not in ("true", "false"):
        return PlainTextResponse("Ungültige Auswahl.", 400)
    if not await projects.set_pinned(user["uid"], project_id, pinned == "true"):
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    return _mutation_response(request, "/ui/projects")


@router.post("/api/projects/{project_id}/archive", response_class=HTMLResponse)
async def project_archive(request: Request, auth: SessionDep, project_id: str, projects: Projects) -> Response:
    """Archive a project (soft-delete); its chats fall back to 'no project'."""
    user, error = await _require_auth_and_csrf(request, auth)
    if error:
        return error
    assert user is not None

    if not await projects.archive(user["uid"], project_id):
        return PlainTextResponse("Projekt nicht gefunden.", 404)
    return _mutation_response(request, "/ui/projects")
