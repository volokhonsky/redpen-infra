"""Вход, выход, свой профиль."""

import logging
import secrets
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

import config
import db
from web import access

router = APIRouter()
logger = logging.getLogger("redpen.api")


@router.post("/api/auth/login")
async def login(request: Request, response: Response):
    """Accept personal token and create session"""
    try:
        body = await request.json()
    except Exception as e:
        logger.error("login: failed to parse JSON body: %s", str(e))
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    
    token = body.get("token", "").strip()

    logger.info("login: attempt with token length=%d", len(token))

    if not token:
        logger.warning("login: empty token provided")
        raise HTTPException(status_code=401, detail="empty token")

    # Check if token is valid
    username = config.EDITOR_TOKENS.get(token)
    if not username:
        logger.warning("login: invalid token (length=%d)", len(token))
        raise HTTPException(status_code=401, detail="invalid token")

    # Вход по токену — это вход агента: его правки ничем не хуже человеческих,
    # но авторство у них другой природы (за ними стоит прогон, agent_runs).
    user = db.get_or_create_agent_actor(username)
    session_id = db.create_session(user["id"])
    access.set_session_cookie(response, session_id)

    logger.info("login: success agent=%s userId=%s", username, user["id"])
    return {"userId": user["id"], "username": username, "kind": user["kind"]}


@router.get("/api/auth/csrf")
def get_csrf(user: Dict[str, Any] = Depends(access.require_user)):
    """Issue a CSRF token bound to the current session (requires login)"""
    csrf_token = f"csrf-{secrets.token_hex(16)}"
    db.set_session_csrf(user["sessionId"], csrf_token)
    logger.info("csrf: token issued length=%d", len(csrf_token))
    return {"csrfToken": csrf_token}


@router.get("/api/auth/me")
def get_me(response: Response, user: Dict[str, Any] = Depends(access.require_user)):
    """Return current user info from session"""
    # Личность и роль актора: кэшировать нечего и негде. На общей машине
    # соседний вход не должен вытащить чужой ответ из истории/bfcache, а смена
    # роли обязана быть видна сразу. У /api/* нет Cache-Control ни на одном
    # ярусе (Caddy проксирует, nginx-кэш — только для статики), поэтому ставим
    # здесь.
    response.headers["Cache-Control"] = "no-store"
    logger.info("auth/me: success userId=%s role=%s", user["userId"], user["role"])
    return {
        "userId": user["userId"],
        "role": user["role"],
        "kind": user["kind"],
        "displayName": user["displayName"],
        # username: подпись актора в интерфейсе; email и аватара больше нет.
        "username": user["username"],
    }


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    """Delete the current session and clear its cookie"""
    session_id = request.cookies.get("redpen_session")
    if session_id:
        db.delete_session(session_id)
    response.delete_cookie("redpen_session")
    return {"ok": True}


@router.post("/api/auth/google")
async def auth_google(request: Request, response: Response):
    """Verify a Google ID-token (GIS) and create a session for the user"""
    if not config.GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="google auth is not configured")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    credential = body.get("credential") if isinstance(body, dict) else None
    if not isinstance(credential, str) or not credential.strip():
        raise HTTPException(status_code=400, detail="credential is required")

    try:
        # В пуле потоков: проверка идёт по сети к Google и считает подпись, а
        # API работает одним воркером — на время этого вызова вставал весь
        # сервис, включая /api/health.
        claims = await run_in_threadpool(access.verify_google_token, credential)
    except Exception as e:
        logger.warning("google auth: token verification failed: %s", type(e).__name__)
        raise HTTPException(status_code=401, detail="invalid credential")

    # Из токена берётся ровно `sub`. Email, имя и аватар не читаются и никуда
    # не сохраняются: у изъятого сервера должно быть нечего забрать.
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(status_code=401, detail="invalid credential")

    invite = body.get("invite") if isinstance(body, dict) else None
    try:
        user = db.login_with_google_sub(sub, invite_code=invite)
    except db.IdentityError:
        logger.error("google auth: IDENTITY_PEPPER is not configured")
        raise HTTPException(status_code=503, detail="identity is not configured")

    if user is None:
        # Не «неверный пароль», а «доступ не выдан»: круг участников закрыт, и
        # вход в него — только по коду, переданному вне системы.
        logger.info("google auth: rejected, no account and no valid invite")
        raise HTTPException(status_code=403, detail="invite required")

    session_id = db.create_session(user["id"])
    access.set_session_cookie(response, session_id)

    logger.info("google auth: success userId=%s role=%s", user["id"], user["role"])
    return {
        "userId": user["id"],
        "role": user["role"],
        "kind": user["kind"],
        "displayName": user["displayName"],
    }


@router.post("/api/auth/display-name")
async def set_display_name(request: Request, user: Dict[str, Any] = Depends(access.require_csrf)):
    """Выбрать псевдоним. Это единственное имя, которым система оперирует."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    name = body.get("displayName") if isinstance(body, dict) else None
    if name is not None and not isinstance(name, str):
        raise HTTPException(status_code=400, detail="displayName must be a string")
    if isinstance(name, str) and len(name.strip()) > 60:
        raise HTTPException(status_code=400, detail="displayName must be at most 60 characters")
    updated = db.set_display_name(user["userId"], name)
    return {"user": updated}


@router.post("/api/auth/leave")
def leave_project(user: Dict[str, Any] = Depends(access.require_csrf)):
    """«Покинуть проект»: то же, что admin retire, но по своей воле."""
    db.retire_user(user["userId"])
    logger.info("auth: user left userId=%s", user["userId"])
    return {"ok": True}
