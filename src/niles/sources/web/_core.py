# SPDX-License-Identifier: AGPL-3.0-only
"""Web GUI shared infrastructure — router, templates, auth guards, helpers.

UI language: German (de) -- intentional design choice for the target user.
"""

import hmac
import logging
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from niles.types import AppState, ChatInfo

if TYPE_CHECKING:
    from niles.chat_store import ChatStore
    from niles.config import Settings
    from niles.types import WhatsAppSession
    from niles.whatsapp_store import WhatsAppSessionStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ui", tags=["web-ui"])


def _state(request: Request) -> AppState:
    """Return typed app.state for mypy attribute resolution."""
    return request.app.state  # type: ignore[return-value]  # AppState protocol not recognized by mypy


_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent / "templates"
_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static"


def _asset_hash() -> str:
    """Content hash shared by versioned CSS and JavaScript assets."""
    import hashlib

    h = hashlib.sha256()
    found = False
    for rel in ("css/style.css", "js/app.js", "js/workspace.js"):
        path = _STATIC_DIR / rel
        if path.exists():
            h.update(path.read_bytes())
            found = True
    return h.hexdigest()[:8] if found else "0"


_ASSET_VERSION = _asset_hash()


class _NilesTemplates(Jinja2Templates):
    """Jinja2Templates with automatic CSP nonce injection."""

    def TemplateResponse(  # type: ignore[override]  # Starlette TemplateResponse signature
        self,
        request: Request,
        name: str,
        context: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> HTMLResponse:
        ctx = context or {}
        ctx.setdefault("csp_nonce", getattr(request.state, "csp_nonce", ""))
        ctx.setdefault("v", _ASSET_VERSION)
        return super().TemplateResponse(request, name, ctx, **kwargs)


templates = _NilesTemplates(directory=str(_TEMPLATES_DIR))

# --- Constants ---

SESSION_COOKIE_NAME = "niles_session"
CSRF_COOKIE_NAME = "niles_csrf"
COOKIE_MAX_AGE = 7 * 24 * 3600  # 7 days

_CHAT_PAGE_SIZE = 20

_USER_EDITABLE_SETTINGS = {
    "feature_briefing_daily",
    "feature_briefing_weekly",
    "briefing_daily_time",
    "briefing_weekly_time",
}

# Google OAuth endpoints
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"


# --- Security helpers ---


def _is_secure_context(request: Request) -> bool:
    """Detect whether the request arrived over HTTPS (directly or via reverse proxy)."""
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def _get_serializer(request: Request) -> URLSafeTimedSerializer:
    """Get the session serializer using dedicated session_secret."""
    return URLSafeTimedSerializer(request.app.state.settings.session_secret)


def _get_session_user(request: Request) -> dict | None:
    """Verify signed session cookie and return user data or None.

    Returns dict with keys: uid, email, display_name, avatar_url.
    """
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not token or len(token) > 4096:
        return None
    try:
        serializer = _get_serializer(request)
        return serializer.loads(token, max_age=COOKIE_MAX_AGE)
    except BadSignature, SignatureExpired:
        return None


def _create_session_cookie(request: Request, response: Response, user: dict) -> None:
    """Set signed session cookie with user data."""
    serializer = _get_serializer(request)
    token = serializer.dumps(
        {
            "uid": user["id"],
            "email": user["email"],
            "display_name": user.get("display_name", user["email"]),
            "avatar_url": user.get("avatar_url") or "",
            "is_admin": user.get("is_admin", False),
        }
    )
    is_secure = _is_secure_context(request)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=is_secure,
        samesite="lax",  # "lax" needed for OAuth redirect flow
    )


def _verify_csrf(request: Request) -> bool:
    """Validate double-submit CSRF token (cookie vs header)."""
    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
    csrf_header = request.headers.get("x-csrf-token", "")
    if not csrf_cookie or not csrf_header:
        return False
    return hmac.compare_digest(csrf_cookie, csrf_header)


def _ensure_csrf_cookie(request: Request, response: Response) -> None:
    """Set CSRF cookie if not already present."""
    if CSRF_COOKIE_NAME not in request.cookies:
        is_secure = _is_secure_context(request)
        response.set_cookie(
            CSRF_COOKIE_NAME,
            secrets.token_urlsafe(32),
            max_age=COOKIE_MAX_AGE,
            httponly=False,
            secure=is_secure,
            samesite="strict",
        )


def _set_csrf_cookie(request: Request, response: Response) -> None:
    """Always set a fresh CSRF cookie (used after login)."""
    is_secure = _is_secure_context(request)
    response.set_cookie(
        CSRF_COOKIE_NAME,
        secrets.token_urlsafe(32),
        max_age=COOKIE_MAX_AGE,
        httponly=False,
        secure=is_secure,
        samesite="strict",
    )


async def _require_auth_and_csrf(
    request: Request,
) -> tuple[dict | None, Response | None]:
    """Check session + CSRF + user existence in DB.

    Returns (user_dict, None) or (None, error_response).
    Invalidates session cookie when the user row no longer exists (e.g. after
    a database reset while the browser still holds a signed cookie).
    """
    user = _get_session_user(request)
    if user is None:
        return None, PlainTextResponse("Bitte erneut anmelden.", status_code=401, headers={"HX-Redirect": "/ui/login"})
    if not _verify_csrf(request):
        return None, PlainTextResponse("Bitte Seite neu laden.", status_code=403, headers={"HX-Redirect": "/ui/login"})

    # Verify user still exists in DB and refresh is_admin from DB
    uid = user.get("uid")
    user_store = getattr(request.app.state, "user_store", None)
    if uid and user_store:
        db_row = await user_store.get_by_id(uid)
        if db_row is None:
            logger.warning("Stale session: user_id=%s not in users table", uid)
            response = PlainTextResponse(
                "Bitte erneut anmelden.", status_code=401, headers={"HX-Redirect": "/ui/login"}
            )
            response.delete_cookie(SESSION_COOKIE_NAME)
            response.delete_cookie(CSRF_COOKIE_NAME)
            return None, response
        # Keep is_admin in sync with DB (session cookie may be stale)
        user["is_admin"] = db_row.get("is_admin", False)

    return user, None


async def _require_admin(
    request: Request,
) -> tuple[dict | None, Response | None]:
    """Check session + CSRF + admin status. Returns (user, None) or (None, error).

    Use for mutating endpoints (POST/DELETE) that need CSRF protection.
    """
    user, error = await _require_auth_and_csrf(request)
    if error:
        return None, error
    assert user is not None
    if not user.get("is_admin"):
        return None, Response(status_code=403, headers={"HX-Redirect": "/ui/settings"})
    return user, None


async def _require_auth_page(
    request: Request,
) -> tuple[dict | None, Response | None]:
    """Check session + verify user exists in DB (no CSRF). For GET pages.

    Invalidates session when the user row no longer exists in the DB.
    """
    user = _get_session_user(request)
    if user is None:
        return None, RedirectResponse(url="/ui/login", status_code=303)

    uid = user.get("uid")
    user_store = getattr(request.app.state, "user_store", None)
    if uid and user_store:
        db_row = await user_store.get_by_id(uid)
        if db_row is None:
            response = RedirectResponse(url="/ui/login", status_code=303)
            response.delete_cookie(SESSION_COOKIE_NAME)
            response.delete_cookie(CSRF_COOKIE_NAME)
            return None, response
        user["is_admin"] = db_row.get("is_admin", False)

    return user, None


async def _require_admin_page(
    request: Request,
) -> tuple[dict | None, Response | None]:
    """Check session + admin status (no CSRF). For GET admin pages."""
    user, error = await _require_auth_page(request)
    if error:
        return None, error
    assert user is not None
    if not user.get("is_admin"):
        return None, RedirectResponse(url="/ui/settings", status_code=303)
    return user, None


def _user_chat_id(user: dict) -> str:
    """Legacy per-user web chat key (backfilled as the user's first chat in 013)."""
    return f"web-user-{user['uid']}"


def _workspace_action(request: Request) -> bool:
    return request.headers.get("x-workspace") == "1"


def _mutation_response(request: Request, redirect: str, **headers: str) -> Response:
    if _workspace_action(request):
        return Response(status_code=204, headers=headers)
    return HTMLResponse("", headers={"HX-Redirect": redirect})


async def _workspace_context(
    request: Request,
    user: dict,
    *,
    active_chat: str = "",
    project_id: str = "",
    channel: str = "web",
    readonly: bool = False,
    select_default: bool = False,
) -> dict[str, Any]:
    state = _state(request)
    uid = user["uid"]
    projects = await state.project_store.list_for_user(uid)
    chats = await state.chat_store.list_for_user(uid)
    if select_default and not active_chat and not readonly:
        if not chats:
            created = await state.chat_store.create(uid)
            first = await state.chat_store.get(uid, created)
            if first:
                chats.append(first)
        if chats:
            active_chat = chats[0]["chat_id"]

    groups: dict[str, list[ChatInfo]] = {p["id"]: [] for p in projects}
    groups[""] = []
    current_chat = None
    for chat in chats:
        key = chat["project_id"] or ""
        if key not in groups:
            continue
        groups[key].append(chat)
        if chat["chat_id"] == active_chat:
            current_chat = chat
            project_id = key
    settings = state.settings
    channels = [("web", "Web-Chat")]
    if settings.signal_api_url and settings.signal_phone_number:
        channels.append(("signal", "Signal"))
    return {
        "user": user,
        "projects": projects,
        "chats": [c for c in chats if (c["project_id"] or "") in groups],
        "groups": groups,
        "active_chat": active_chat,
        "current_chat": current_chat,
        "project": next((p for p in projects if p["id"] == project_id), None),
        "channel": channel,
        "readonly": readonly,
        "available_channels": channels,
        "vikunja_url": settings.vikunja_public_url or "",
        "feature_search": settings.feature_search,
        "feature_notion": settings.feature_notion and bool(getattr(state, "notion_retriever", None)),
    }


async def _resolve_active_chat(chat_store: "ChatStore", user: dict, chat_param: str | None) -> str:
    """Resolve the active web chat for a user to a conversations.chat_id.

    Honors an explicit ``chat`` param only if it belongs to the user (ownership
    guard); otherwise falls back to the most recently active chat, or lazily
    creates one for brand-new users.
    """
    uid = user["uid"]
    if chat_param:
        chat = await chat_store.get(uid, chat_param)
        if chat:
            return chat["chat_id"]
    chats = await chat_store.list_for_user(uid)
    if chats:
        return chats[0]["chat_id"]
    return await chat_store.create(uid)


async def _maybe_provision_vikunja(request: Request, user_id: int, email: str, *, password: str | None = None) -> None:
    """Auto-provision Vikunja account after login (no-op if not configured).

    When *password* is provided (password login), syncs it to Vikunja so the
    user can log into Vikunja with the same credentials.  Without password
    (Google OAuth), falls back to HMAC-derived internal password.
    """
    provisioner = request.app.state.vikunja_provisioner
    if provisioner:
        if password:
            await provisioner.sync_password(user_id, email, password)
        else:
            await provisioner.ensure_provisioned(user_id, email)


async def _resolve_channel(
    user: dict,
    channel: str,
    wa_store: "WhatsAppSessionStore | None",
    wa_session: "WhatsAppSession | None" = None,
    signal_phone: str = "",
    *,
    chat_store: "ChatStore | None" = None,
    chat_param: str | None = None,
) -> tuple[str, bool]:
    """Resolve channel name to (chat_id, readonly).

    For the web channel the active chat is resolved via ``chat_store`` (honoring
    ``chat_param``); WhatsApp/Signal stay single read-only self-chats. Falls back
    to the legacy per-user web key when no chat_store is supplied.
    Accepts an optional pre-fetched wa_session to avoid duplicate DB queries.
    """
    if channel == "whatsapp":
        session = wa_session
        if session is None and wa_store:
            session = await wa_store.get_session(user["uid"])
        phone_number = session.get("phone_number") if session else None
        if phone_number:
            chat_id = f"wa-self-{phone_number.replace('+', '').replace(' ', '')}"
            return chat_id, True
    if channel == "signal" and signal_phone:
        phone_digits = signal_phone.lstrip("+").replace(" ", "")
        return f"signal-self-{phone_digits}", True
    if chat_store is not None:
        return await _resolve_active_chat(chat_store, user, chat_param), False
    return _user_chat_id(user), False


def _google_configured(request: Request) -> bool:
    """Check if Google OAuth credentials are configured."""
    s = request.app.state.settings
    return bool(s.google_client_id and s.google_client_secret)


def _build_redirect_uri(request: Request, path: str = "/ui/callback/google") -> str:
    """Build Google OAuth redirect URI from configured base_url.

    Raises ValueError if base_url is not configured — OAuth requires a
    stable redirect URI and trusting X-Forwarded-Host is unsafe.
    """
    base_url = request.app.state.settings.base_url
    if not base_url:
        raise ValueError("BASE_URL must be configured for OAuth")
    return f"{base_url.rstrip('/')}{path}"


def _safe_settings_dict(settings: "Settings") -> dict:
    """Build a safe dict of settings values for templates (no __dict__ access)."""
    text_settings = {}
    for key in ["llm_base_url", "llm_model"]:
        text_settings[key] = getattr(settings, key)

    infra = {
        "postgres_host": settings.postgres_host,
        "postgres_port": settings.postgres_port,
        "postgres_db": settings.postgres_db,
        "postgres_user": settings.postgres_user,
        "postgres_password": "********",
        "evolution_api_url": settings.evolution_api_url,
        "evolution_api_key": "********",
        "caldav_url (Legacy)": settings.caldav_url,
        "caldav_user (Legacy)": settings.caldav_user,
        "caldav_password (Legacy)": "********" if settings.caldav_password else "(not set)",
    }

    briefing = {
        "feature_briefing_daily": getattr(settings, "feature_briefing_daily", False),
        "feature_briefing_weekly": getattr(settings, "feature_briefing_weekly", False),
        "briefing_daily_time": getattr(settings, "briefing_daily_time", "07:30"),
        "briefing_weekly_time": getattr(settings, "briefing_weekly_time", "07:15"),
        "briefing_channel": getattr(settings, "briefing_channel", "whatsapp"),
    }

    weather = {
        "weather_latitude": getattr(settings, "weather_latitude", ""),
        "weather_longitude": getattr(settings, "weather_longitude", ""),
        "weather_location_name": getattr(settings, "weather_location_name", ""),
    }

    return {
        "feature_whatsapp_send_others": getattr(settings, "feature_whatsapp_send_others", False),
        "feature_signal_send_others": getattr(settings, "feature_signal_send_others", False),
        "llm_thinking": getattr(settings, "llm_thinking", False),
        "text_settings": text_settings,
        "general": {"timezone": settings.timezone, "log_level": settings.log_level},
        "infra": infra,
        "briefing": briefing,
        "weather": weather,
        "feature_search": getattr(settings, "feature_search", False),
        "feature_notion": getattr(settings, "feature_notion", False),
    }
