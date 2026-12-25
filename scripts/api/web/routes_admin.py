"""Администрирование: приглашения, участники, журнал, перепубликация."""

import logging
import hashlib
import hmac
import os
import time
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

import config
import db
import publisher
from web import access, logs

router = APIRouter()
logger = logging.getLogger("redpen.api")


# Setup Jinja2 templates
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


#: Сколько строк с конца лога показывает страница просмотра и сколько
#: разрешено запросить у /api/logs. Верхний предел нужен, потому что файл
#: ротируемый, но всё же крупный: до 2026-09-05 обе ручки читали его целиком.
LOG_PAGE_LINES = 500
MAX_LOG_LINES = 5000


@router.get("/logs")
def logs_page(request: Request, user: Dict[str, str] = Depends(access.require_admin)):
    """Serve logs viewer page"""
    try:
        logs_data = []

        for line in logs.tail_lines(logs.LOG_FILE, LOG_PAGE_LINES):
            if line.strip():
                logs_data.append(logs.parse_log_line(line))

        return templates.TemplateResponse("logs.html", {
            "request": request,
            "data": logs_data,
            "log_type": "API Logs"
        })
    except Exception as e:
        logger.exception("failed to render logs page")
        return HTMLResponse(f"<h1>Error loading logs</h1><p>{str(e)}</p>", status_code=500)


@router.get("/api/logs")
def get_logs_json(lines: int = 100, user: Dict[str, str] = Depends(access.require_admin)):
    """Return logs as JSON"""
    if lines < 1 or lines > MAX_LOG_LINES:
        raise HTTPException(status_code=400,
                            detail=f"lines must be between 1 and {MAX_LOG_LINES}")
    try:
        logs_data = []
        tail = logs.tail_lines(logs.LOG_FILE, lines)
        for line in tail:
            if line.strip():
                logs_data.append(logs.parse_log_line(line))

        return {
            # `total_lines` раньше означало «сколько строк в файле», и ради
            # этого числа файл читался целиком. Теперь — сколько строк
            # прочитано с конца.
            "total_lines": len(tail),
            "returned_lines": len(logs_data),
            "logs": logs_data
        }
    except Exception as e:
        logger.exception("failed to read log file")
        return {"error": str(e), "logs": []}


@router.get("/api/admin/invites")
def get_invites(user: Dict[str, Any] = Depends(access.require_admin)):
    """Выданные приглашения. Кодов здесь нет — в БД лежат только их хеши."""
    return {"invites": db.list_invites()}


@router.post("/api/admin/invites")
async def create_invite(request: Request, user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Выписать одноразовое приглашение.

    Код возвращается ровно один раз и передаётся человеку вне системы. Ни email,
    ни имени приглашаемого система не знает и знать не должна: список участников
    в открытом виде — это и есть то, чего мы не храним."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    role = body.get("role") if isinstance(body, dict) else None
    note = body.get("note") if isinstance(body, dict) else None
    if role is None:
        role = "editor"
    if role not in ("viewer", "editor", "admin"):
        raise HTTPException(status_code=400,
                            detail="role must be viewer, editor or admin")
    if note is not None and not isinstance(note, str):
        raise HTTPException(status_code=400, detail="note must be a string")
    if isinstance(note, str) and len(note) > 200:
        raise HTTPException(status_code=400, detail="note must be at most 200 characters")

    code, invite = db.create_invite(role=role, note=note, created_by=user["userId"])
    logger.info("admin: invite created role=%s by=%s", role, user["userId"])
    # Единственный раз, когда код виден. Потерянный не восстанавливается.
    return {"code": code, "invite": invite, "invites": db.list_invites()}


@router.delete("/api/admin/invites/{codeHash}")
def revoke_invite(codeHash: str, user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    if not db.revoke_invite(codeHash):
        raise HTTPException(status_code=404, detail="not found or already used")
    logger.info("admin: invite revoked by=%s", user["userId"])
    return {"invites": db.list_invites()}


@router.post("/api/admin/users/{userId}/role")
async def set_user_role(userId: int, request: Request,
                        user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    role = body.get("role") if isinstance(body, dict) else None
    try:
        updated = db.set_user_role(userId, role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="user not found")
    logger.info("admin: role set userId=%s role=%s by=%s", userId, role, user["userId"])
    return {"user": updated}


@router.post("/api/admin/users/{userId}/retire")
def retire_user(userId: int, user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Отвязать участника от аккаунта, сохранив связность истории."""
    updated = db.retire_user(userId)
    if updated is None:
        raise HTTPException(status_code=404, detail="user not found")
    logger.info("admin: user retired userId=%s by=%s", userId, user["userId"])
    return {"user": updated}


@router.post("/api/admin/publish-all")
def admin_publish_all(user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Republish every page in the DB to PUBLISH_DIR (volume self-heal / manual repair).

    Обработчик синхронный намеренно (`def`, а не `async def`): FastAPI уводит
    такой обработчик в пул потоков, и обход девятисот страниц перестаёт
    останавливать весь API — включая /api/health, который во время обхода
    молчал."""
    try:
        result = publisher.publish_all()
    except publisher.PublishAllBusy:
        raise HTTPException(status_code=409, detail="publish-all is already running")
    logger.info("admin: publish-all pages=%d failed=%d by=%s",
                result["pages"], result["failed"], user["userId"])
    return result


#: Насколько старой может быть подпись content-sync. Контейнеры на одной машине,
#: часы у них общие.
_REPUBLISH_MAX_AGE = 300


@router.post("/api/internal/republish", status_code=202)
def internal_republish(request: Request):
    """content-sync выложил статику из git: перерисовать страницы читателя.

    Ответ сразу, работа в фоне. Маршрут виден и снаружи (Caddy проксирует весь
    хост API), поэтому закрыт подписью: HMAC от метки времени секретом
    WEBHOOK_SECRET. Вторая половина — content_sync.republish_signature."""
    if not config.WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="republish is not configured")
    timestamp = request.headers.get("X-Sync-Timestamp", "")
    signature = request.headers.get("X-Sync-Signature", "")
    expected = hmac.new(config.WEBHOOK_SECRET.encode("utf-8"),
                        f"republish:{timestamp}".encode("utf-8"), hashlib.sha256).hexdigest()
    fresh = (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12
             and abs(time.time() - int(timestamp)) <= _REPUBLISH_MAX_AGE)
    if not fresh or not hmac.compare_digest(expected.encode("utf-8"),
                                            signature.encode("utf-8")):
        raise HTTPException(status_code=401, detail="bad signature")
    publisher.request_publish_all("content-sync")
    return {"ok": True}


@router.get("/api/admin/users")
def get_admin_users(user: Dict[str, Any] = Depends(access.require_admin)):
    return {"users": db.list_users()}
