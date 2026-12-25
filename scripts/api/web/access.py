"""Кто обращается: сессия, CSRF, роли. Зависимости маршрутов."""

import secrets
from typing import Any, Dict, Optional

from fastapi import Depends, HTTPException, Request, Response

import config
import db


def set_session_cookie(response: Response, session_id: str) -> None:
    response.set_cookie(
        "redpen_session",
        session_id,
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE,
        max_age=db.SESSION_TTL_SECONDS,
    )


def verify_google_token(credential: str) -> Dict[str, Any]:
    """Verify a Google ID-token (JWT) and return its claims. Wrapped in its
    own function so tests can monkeypatch it instead of hitting the network."""
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests

    return id_token.verify_oauth2_token(credential, google_requests.Request(), config.GOOGLE_CLIENT_ID)


async def require_user(request: Request) -> Dict[str, Any]:
    """FastAPI dependency: return the session+user data or raise 401."""
    session_id = request.cookies.get("redpen_session")
    result = db.get_session(session_id) if session_id else None
    if not result:
        raise HTTPException(status_code=401, detail="not authenticated")
    session, user = result
    return {
        "sessionId": session["id"],
        "csrf": session["csrf"],
        "userId": user["id"],
        "kind": user["kind"],
        "displayName": user["displayName"],
        "role": user["role"],
        # username: подпись актора в интерфейсе. Псевдоним, а не имя из Google —
        # его там больше нет (docs/anonymity-model.md).
        "username": user["displayName"] or f"Участник №{user['id']}",
    }


async def get_optional_user(request: Request) -> Optional[Dict[str, Any]]:
    """Like require_user, but returns None instead of raising 401 -- used by
    endpoints that behave differently for anonymous/viewer vs editor/admin
    without requiring a session (e.g. GET /api/editor/{docId}/{pageNum})."""
    session_id = request.cookies.get("redpen_session")
    result = db.get_session(session_id) if session_id else None
    if not result:
        return None
    session, user = result
    return {
        "sessionId": session["id"],
        "csrf": session["csrf"],
        "userId": user["id"],
        "kind": user["kind"],
        "displayName": user["displayName"],
        "role": user["role"],
        "username": user["displayName"] or f"Участник №{user['id']}",
    }


async def require_csrf(request: Request, user: Dict[str, str] = Depends(require_user)) -> Dict[str, str]:
    """FastAPI dependency: verify X-CSRF-Token against the session-bound token."""
    header_token = request.headers.get("X-CSRF-Token")
    session_csrf = user.get("csrf")
    if not header_token or not session_csrf or not secrets.compare_digest(header_token, session_csrf):
        raise HTTPException(status_code=403, detail="invalid csrf token")
    return user


#: Лестница ролей: viewer < editor < admin.
#:
#: `reviewer` упразднён 2026-08-31 вместе со слиянием интерфейсов. Он обещал
#: отделить «принимать чужое» от «писать», но ни одна ветка кода этого не
#: делала: роль была равна editor в API и не пускалась вовсе в кабинете.
#: Существующие строки переводит миграция `2026-08-31-retire-reviewer`.
EDITOR_ROLES = ("editor", "admin")


async def require_editor(user: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
    """FastAPI dependency: authenticated + CSRF-checked + editor role or above."""
    if user.get("role") not in EDITOR_ROLES:
        raise HTTPException(status_code=403, detail="editor role required")
    return user


async def require_admin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """FastAPI dependency: authenticated + admin role (no CSRF; GET-only usage)."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return user


async def require_admin_csrf(user: Dict[str, Any] = Depends(require_csrf)) -> Dict[str, Any]:
    """FastAPI dependency: authenticated + CSRF-checked + admin role."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return user


#: Резюме правки: одна строка, а не второй текст замечания.


async def require_editor_read(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Editor role or above, no CSRF (GET-only cabinet list endpoints)."""
    if user.get("role") not in EDITOR_ROLES:
        raise HTTPException(status_code=403, detail="editor role required")
    return user
