"""Сборка приложения FastAPI: middleware, маршруты, старт.

Сами маршруты — в web/routes_*.py, хранилище — в store/, публикация — publisher.py.
Запуск: uvicorn main:app --app-dir scripts/api."""

import threading
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# Optional .env loading. Раньше config: он читает окружение при импорте.
try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

import _paths  # noqa: E402,F401
import config  # noqa: E402
import db  # noqa: E402
import publisher  # noqa: E402
from web import (  # noqa: E402
    limits, logs, routes_admin, routes_auth, routes_editor, routes_feedback,
    routes_remarks, routes_survey)

logger = logs.setup_logger()

app = FastAPI()

# CORS configuration
#
# "*" + allow_credentials=True is an invalid combination (and browsers reject
# it): wildcard origins can't carry cookies, so only allow credentials when a
# real, explicit origin list is configured.

allow_origins, allow_credentials = config.cors_settings(config.CORS_ALLOW_ORIGINS or ["*"])
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=allow_credentials,
    # PATCH обязателен: узкие операции редактора (status/category/tags) ходят
    # именно им, а браузер шлёт на них предварительный OPTIONS — без метода в
    # списке он получает 400 и запрос до сервера не доходит вовсе. Список
    # писался до появления этих операций и за ними не поехал.
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    # X-Survey-Token — опознание респондента опроса: он ходит с другого
    # источника (сайт), а токен вместо куки выбран как раз затем, чтобы
    # не заводить CSRF там, где её можно не заводить.
    allow_headers=["Content-Type", "X-CSRF-Token", "X-Survey-Token"],
)

# После CORS, то есть снаружи него: отказ по частоте не должен ничего стоить.
app.middleware("http")(limits.rate_limit)

for _module in (routes_auth, routes_admin, routes_editor, routes_remarks,
                routes_feedback, routes_survey):
    app.include_router(_module.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


#: Поток восстановления тома со старта. Хранится, чтобы тесту было чего
#: дождаться: в бою его никто не ждёт, в том и смысл.
_startup_publish_thread: Optional[threading.Thread] = None


@app.on_event("startup")
async def on_startup() -> None:
    db.init_db()
    logger.info("service started LOG_LEVEL=%s db_path=%s publish_dir=%s",
                config.LOG_LEVEL, config.DB_PATH, config.PUBLISH_DIR or "-")

    # Self-heal the published static volume (e.g. after a fresh/recreated
    # container): republish everything already in the DB.
    #
    # В отдельном потоке, а не здесь: обход занимает порядка девятисот страниц,
    # и до 2026-09-05 он выполнялся до готовности API — перезапуск контейнера
    # выглядел как недоступность сервиса. Комментарий обещал «never block
    # startup», но обещание не исполнялось.
    if config.PUBLISH_DIR:
        global _startup_publish_thread
        _startup_publish_thread = publisher.request_publish_all("startup")


# Allow running with `python main.py` for local dev

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=False, workers=1, proxy_headers=True)
