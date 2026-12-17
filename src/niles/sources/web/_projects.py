# SPDX-License-Identifier: AGPL-3.0-only
"""Project routes: overview, detail, create/update/archive (Phase B)."""

import logging

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse

from ._core import (
    _ensure_csrf_cookie,
    _require_auth_and_csrf,
    _require_auth_page,
    router,
    templates,
)

logger = logging.getLogger(__name__)


@router.get("/projects", response_class=HTMLResponse)
async def projects_page(request: Request) -> Response:
    """Project overview: the user's projects with chat counts."""
    user, error = await _require_auth_page(request)
    if error:
        return error
    assert user is not None

    projects = await request.app.state.project_store.list_for_user(user["uid"])
    response = templates.TemplateResponse(
        request,
        "projects.html",
        {
            "active_page": "projects",
            "user": user,
            "projects": projects,
            "vikunja_url": request.app.state.settings.vikunja_public_url or "",
        },
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_detail_page(request: Request, project_id: str) -> Response:
    """Project detail: custom instructions + the chats inside the project."""
    user, error = await _require_auth_page(request)
    if error:
        return error
    assert user is not None

    project = await request.app.state.project_store.get(user["uid"], project_id)
    if project is None:
        return Response(status_code=404, headers={"HX-Redirect": "/ui/projects"})
    chats = await request.app.state.chat_store.list_for_project(user["uid"], project_id)
    response = templates.TemplateResponse(
        request,
        "project_detail.html",
        {
            "active_page": "projects",
            "user": user,
            "project": project,
            "chats": chats,
            "vikunja_url": request.app.state.settings.vikunja_public_url or "",
        },
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.post("/api/projects", response_class=HTMLResponse)
async def project_create(
    request: Request,
    name: str = Form(...),
    instructions: str = Form(default=""),
) -> Response:
    """Create a project and open its detail page."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    if len(name) > 120 or len(instructions) > 4000:
        return Response(status_code=400, content="Name oder Instruktionen zu lang.")

    project_id = await request.app.state.project_store.create(user["uid"], name, instructions)
    return HTMLResponse("", headers={"HX-Redirect": f"/ui/projects/{project_id}"})


@router.patch("/api/projects/{project_id}", response_class=HTMLResponse)
async def project_update(
    request: Request,
    project_id: str,
    name: str = Form(...),
    instructions: str = Form(default=""),
) -> Response:
    """Update a project's name + custom instructions."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    if len(name) > 120 or len(instructions) > 4000:
        return Response(status_code=400, content="Name oder Instruktionen zu lang.")

    updated = await request.app.state.project_store.update(user["uid"], project_id, name, instructions)
    if not updated:
        return Response(status_code=404, content="Projekt nicht gefunden.")
    return HTMLResponse("", headers={"HX-Redirect": f"/ui/projects/{project_id}"})


@router.post("/api/projects/{project_id}/archive", response_class=HTMLResponse)
async def project_archive(request: Request, project_id: str) -> Response:
    """Archive a project (soft-delete); its chats fall back to 'no project'."""
    user, error = await _require_auth_and_csrf(request)
    if error:
        return error
    assert user is not None

    await request.app.state.project_store.archive(user["uid"], project_id)
    return HTMLResponse("", headers={"HX-Redirect": "/ui/projects"})
