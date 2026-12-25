"""Ограничение частоты запросов."""

import logging
import hashlib
import threading
import time
from typing import Any, Dict

from fastapi import Request
from fastapi.responses import JSONResponse

import config
import ratelimit

logger = logging.getLogger("redpen.api")


#: Дорогие ручки, открытые всем: проверка Google-токена ходит в сеть и считает
#: подпись, вход по токену сравнивает секреты. Им отдельный, жёсткий предел.
#: Опросные маршруты здесь же, но по другой причине: это единственные
#: анонимные пути записи в системе, и общий предел для них слишком щедр.
AUTH_PATHS = ("/api/auth/google", "/api/auth/login",
              "/api/survey/session", "/api/survey/ratings",
              # `/api/survey/batch` попал сюда 2026-09-05. Он выглядит как
              # обычное чтение, но внутри — два обхода всего пула со связанным
              # NOT EXISTS и ORDER BY RANDOM(), то есть полный проход таблицы с
              # сортировкой на каждый вызов, под общим замком базы. В щедром
              # ведре это 240 таких проходов в минуту с одного захода.
              "/api/survey/batch")

rate_general = ratelimit.TokenBucket(config.RATE_LIMIT_PER_MINUTE, config.RATE_LIMIT_BURST)
rate_auth = ratelimit.TokenBucket(config.RATE_LIMIT_AUTH_PER_MINUTE, config.RATE_LIMIT_AUTH_BURST)


def _limit_key(request: Request, path: str) -> str:
    """Ключ ведра: адрес клиента, а для опроса — заход.

    Опрос — единственный анонимный путь записи, и адрес для него плохой ключ в
    обе стороны. Школьный класс за общим NAT — это один адрес на тридцать
    человек, и один отвечающий отбивал бы остальных. Наоборот, один заход,
    меняющий адрес, получал бы новое ведро на каждую смену. Поэтому там, где
    заход назван, считаем по нему.

    Токен в ключ не кладётся: у ведра свой словарь, и хранить в нём секреты
    незачем. Кладётся хеш."""
    if path.startswith("/api/survey/"):
        token = request.headers.get("X-Survey-Token")
        if token:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
            return f"survey:{digest}"
    return ratelimit.client_key(request)


#: Отбитые запросы считаются, а не пишутся по строке на каждый: строка на
#: каждый отбитый запрос превращала защиту в ускоритель заполнения диска —
#: чем сильнее залив, тем быстрее кончается место. В журнал идёт сводка, и не
#: чаще раза в минуту.
_REFUSED_REPORT_INTERVAL = 60.0
_refused_lock = threading.Lock()
_refused: Dict[str, Any] = {"count": 0, "keys": set(), "since": None}


def _note_refusal(key: str, path: str) -> None:
    """Учесть отбитый запрос; изредка — сводкой в журнал."""
    now = time.monotonic()
    report = None
    with _refused_lock:
        if _refused["since"] is None:
            _refused["since"] = now
        _refused["count"] += 1
        _refused["keys"].add(key)
        if now - _refused["since"] >= _REFUSED_REPORT_INTERVAL:
            report = (_refused["count"], len(_refused["keys"]),
                      now - _refused["since"])
            _refused.update({"count": 0, "keys": set(), "since": now})
    if report:
        logger.warning("rate limit: отбито %d запросов с %d адресов за %.0f с",
                       *report)


def _too_many_requests(request: Request) -> JSONResponse:
    """429 со своими заголовками CORS.

    Заголовки проставляются здесь, потому что этот middleware обёрнут вокруг
    CORSMiddleware и до него ответ не доходит. Без них браузер показывает
    отказ как «нет связи с сервером», а не как «слишком часто»."""
    headers = {"Retry-After": "60"}
    origin = request.headers.get("origin")
    allowed = config.CORS_ALLOW_ORIGINS
    if origin and (allowed == ["*"] or origin in allowed):
        headers["Access-Control-Allow-Origin"] = origin
        if allowed != ["*"]:
            headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(status_code=429,
                        content={"detail": "too many requests"},
                        headers=headers)


async def rate_limit(request: Request, call_next):
    """Ограничить частоту запросов по адресу клиента.

    `/api/health` не ограничивается: это проверка живости, и глушить её значит
    ослепнуть ровно тогда, когда что-то происходит.

    `/logs` попадает сюда наравне с `/api/*`: маршрут читает файл лога и до
    2026-09-05 под ограничитель не попадал вовсе, потому что не начинается
    с `/api/`."""
    path = request.url.path
    if (path.startswith("/api/") or path == "/logs") and path != "/api/health":
        key = _limit_key(request, path)
        bucket = rate_auth if path in AUTH_PATHS else rate_general
        if not bucket.allow(key):
            _note_refusal(key, path)
            return _too_many_requests(request)
    return await call_next(request)
