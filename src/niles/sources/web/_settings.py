# SPDX-License-Identifier: AGPL-3.0-only
"""Settings routes: settings page, update_setting, ollama_models."""

import html as _html
import logging

from fastapi import Form, Query, Request, Response
from fastapi.responses import HTMLResponse


from ...actions.settings import RESTART_SETTINGS
from ._core import (
    _USER_EDITABLE_SETTINGS,
    _ensure_csrf_cookie,
    _require_admin,
    _require_admin_page,
    _require_auth_and_csrf,
    _require_auth_page,
    _safe_settings_dict,
    _workspace_context,
    router,
    templates,
)

from ._deps import SessionDep, ActiveSettings, Agent, SettingsService, WorkspaceDep

logger = logging.getLogger(__name__)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    auth: SessionDep,
    workspace: WorkspaceDep,
    settings_action: SettingsService,
    error: str = Query(default=""),
) -> Response:
    """Settings dashboard (safe dict, no __dict__ access)."""
    user, auth_error = await _require_auth_page(request, auth)
    if auth_error:
        return auth_error
    assert user is not None

    settings = workspace.settings
    safe = _safe_settings_dict(settings)
    pending = {}
    if user.get("is_admin"):
        pending = await settings_action.pending_changes(settings)
        if "feature_search" in pending:
            safe["feature_search"] = pending["feature_search"]

    response = templates.TemplateResponse(
        request,
        "settings.html",
        {
            **await _workspace_context(workspace, user),
            **safe,
            **safe.get("weather", {}),
            "active_page": "settings",
            "restart_required": bool(pending),
            "signal_api_url": bool(settings.signal_api_url),
        },
    )
    _ensure_csrf_cookie(request, response)
    return response


@router.get("/api/settings/ollama_models", response_class=HTMLResponse)
async def ollama_models(
    request: Request, auth: SessionDep, settings: ActiveSettings, settings_action: SettingsService
) -> Response:
    """Return <option> elements for all locally available Ollama models."""
    _user, error = await _require_admin_page(request, auth)
    if error:
        return error

    current_model = settings.llm_model

    try:
        models = await settings_action.list_ollama_models(settings.llm_base_url, current_model)
    except Exception:
        # Ollama unreachable — return single option with current value
        return HTMLResponse(
            f'<option value="{_html.escape(current_model)}" selected>'  # nosemgrep: raw-html-format
            f"{_html.escape(current_model)} (Ollama nicht erreichbar)</option>"
        )

    if not models:
        return HTMLResponse(
            f'<option value="{_html.escape(current_model)}" selected>{_html.escape(current_model)}</option>'  # nosemgrep: raw-html-format
        )

    options = []
    for m in models:
        name = m["name"]
        selected = " selected" if m["selected"] else ""
        options.append(
            f'<option value="{_html.escape(name)}"{selected}>{_html.escape(name)}</option>'  # nosemgrep: raw-html-format
        )

    # If current model is not in the list (e.g. deleted), add it at top
    model_names = [m["name"] for m in models]
    if current_model and current_model not in model_names:
        options.insert(
            0,
            f'<option value="{_html.escape(current_model)}" selected>'  # nosemgrep: raw-html-format
            f"{_html.escape(current_model)} (nicht installiert)</option>",
        )

    return HTMLResponse("\n".join(options))


@router.post("/api/settings/{key}", response_class=HTMLResponse)
async def update_setting(
    request: Request,
    auth: SessionDep,
    settings: ActiveSettings,
    settings_action: SettingsService,
    agent: Agent,
    key: str,
    value: str = Form(...),
) -> Response:
    """Update a single runtime setting."""
    if key in _USER_EDITABLE_SETTINGS:
        _user, error = await _require_auth_and_csrf(request, auth)
    else:
        _user, error = await _require_admin(request, auth)
    if error:
        return error

    try:
        new_settings = await settings_action.update(key, value, settings)
        if key in RESTART_SETTINGS:
            pending = await settings_action.pending_changes(settings)
            return templates.TemplateResponse(
                request,
                "fragments/toast.html",
                {
                    "message": "Gespeichert – Neustart erforderlich" if pending else "Gespeichert",
                    "toast_type": "success",
                    "restart_required": bool(pending),
                },
            )
        # Hot-reload LLM settings on the running agent (lock-protected)
        if key == "llm_model":
            await agent.update_llm(model=new_settings.llm_model)
        elif key == "llm_base_url":
            await agent.update_llm(base_url=new_settings.llm_base_url)
        elif key == "llm_thinking":
            await agent.update_llm(thinking=new_settings.llm_thinking)
        # Keep the instance shared by the startup context, agent and actions.
        setattr(settings, key, getattr(new_settings, key))
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "fragments/toast.html",
            {
                "message": str(e),
                "toast_type": "error",
            },
        )

    return templates.TemplateResponse(
        request,
        "fragments/toast.html",
        {
            "message": f"'{key}' gespeichert",
            "toast_type": "success",
        },
    )
