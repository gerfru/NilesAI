# SPDX-License-Identifier: AGPL-3.0-only
"""Admin user management routes."""

import logging

from fastapi import Form, Request, Response
from fastapi.responses import HTMLResponse

from ...actions.admin import DuplicateEmailError
from ._core import (
    _ensure_csrf_cookie,
    _require_admin,
    _require_admin_page,
    _workspace_context,
    router,
    templates,
)

from ._deps import Admin, SessionDep, WorkspaceDep

logger = logging.getLogger(__name__)


async def _users_page(
    request: Request,
    user: dict,
    admin_action: Admin,
    workspace: WorkspaceDep,
    *,
    error: str | None = None,
    success: str | None = None,
    status_code: int = 200,
) -> Response:
    response = templates.TemplateResponse(
        request,
        "admin_users.html",
        {
            **await _workspace_context(workspace, user),
            "active_page": "admin",
            "current_user": user,
            "users": await admin_action.list_users(),
            "error": error,
            "success": success,
        },
        status_code=status_code,
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(
    request: Request, auth: SessionDep, admin_action: Admin, workspace: WorkspaceDep
) -> Response:
    """Admin page: list and manage users."""
    user, error = await _require_admin_page(request, auth)
    if error:
        return error
    assert user is not None
    return await _users_page(request, user, admin_action, workspace)


@router.post("/api/admin/users")
async def admin_create_user(
    request: Request,
    auth: SessionDep,
    admin_action: Admin,
    workspace: WorkspaceDep,
    email: str = Form(...),
    display_name: str = Form(...),
    password: str = Form(...),
) -> Response:
    """Create a new user with password authentication."""
    user, error = await _require_admin(request, auth)
    if error:
        return error
    assert user is not None

    try:
        new_user = await admin_action.create_user(email, display_name, password)
    except (DuplicateEmailError, ValueError) as e:
        status = 409 if isinstance(e, DuplicateEmailError) else 400
        return await _users_page(request, user, admin_action, workspace, error=str(e), status_code=status)

    logger.info(
        "Admin %s created user: %s (id=%s)",
        user["email"],
        new_user["email"],
        new_user["id"],
    )

    return await _users_page(
        request,
        user,
        admin_action,
        workspace,
        success=f"Benutzer '{new_user['display_name']}' ({new_user['email']}) angelegt.",
    )


@router.post("/api/admin/users/{user_id}/password")
async def admin_reset_password(
    request: Request,
    auth: SessionDep,
    admin_action: Admin,
    user_id: int,
    password: str = Form(...),
) -> Response:
    """Reset password for a user (admin only)."""
    admin, error = await _require_admin(request, auth)
    if error:
        return error
    assert admin is not None

    try:
        await admin_action.reset_password(user_id, password)
    except ValueError as e:
        return Response(content=str(e), status_code=400)
    except KeyError as e:
        return Response(content=str(e), status_code=404)

    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "Admin %s reset password for user_id=%s", admin["email"], user_id
    )
    return Response(
        content="Passwort geändert.",
        headers={"HX-Trigger": "userUpdated"},
    )


@router.post("/api/admin/users/{user_id}/deactivate")
async def admin_deactivate_user(request: Request, auth: SessionDep, admin_action: Admin, user_id: int) -> Response:
    """Deactivate a user (admin only, cannot deactivate own account)."""
    admin, error = await _require_admin(request, auth)
    if error:
        return error
    assert admin is not None

    try:
        await admin_action.deactivate_user(user_id, admin["uid"])
    except ValueError as e:
        return Response(content=str(e), status_code=400)
    except KeyError as e:
        return Response(content=str(e), status_code=404)

    logger.info(
        "Admin %s deactivated user_id=%s",
        admin["email"],
        user_id,
    )
    return Response(
        content="Benutzer deaktiviert.",
        headers={"HX-Trigger": "userUpdated"},
    )


@router.delete("/api/admin/users/{user_id}")
async def admin_delete_user(request: Request, auth: SessionDep, admin_action: Admin, user_id: int) -> Response:
    """Permanently delete a user and all data (GDPR Art. 17, admin only)."""
    admin, error = await _require_admin(request, auth)
    if error:
        return error
    assert admin is not None

    try:
        await admin_action.hard_delete_user(user_id, admin["uid"])
    except ValueError as e:
        return Response(content=str(e), status_code=400)
    except KeyError as e:
        return Response(content=str(e), status_code=404)

    logger.info(
        "Admin %s hard-deleted user_id=%s (GDPR Art. 17)",
        admin["email"],
        user_id,
    )
    return Response(
        content="User und alle Daten gelöscht.",
        headers={"HX-Trigger": "userUpdated"},
    )
