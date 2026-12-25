"""Соединение с SQLite и замок на него. Одно соединение на процесс: воркер один."""

import logging
import os
import sqlite3
import threading
from datetime import datetime
from typing import Optional


logger = logging.getLogger("redpen.api")

_conn: Optional[sqlite3.Connection] = None


class _ConnectionLock:
    """Замок на общее соединение, который не оставляет за собой чужих хвостов.

    Соединение одно на весь процесс. Если запись падала между первым запросом и
    `commit()`, незавершённая транзакция оставалась открытой, и следующее же
    сохранение — чужое — фиксировало её остаток вместе со своим: замечание
    появлялось без ревизии в журнале. Поэтому выход из блока по исключению
    откатывает всё, что не зафиксировано.

    Откат сделан здесь, а не в каждой функции: через `with lock` идёт любая
    работа с базой, включая служебные скрипты, и забыть его нельзя."""

    def __init__(self) -> None:
        self._mutex = threading.Lock()

    def __enter__(self) -> "_ConnectionLock":
        self._mutex.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is not None and _conn is not None and _conn.in_transaction:
                _conn.rollback()
        finally:
            self._mutex.release()


lock = _ConnectionLock()


def now_iso() -> str:
    return datetime.utcnow().isoformat()


#: Сколько ждать освобождения базы, прежде чем ответить ошибкой (мс).
BUSY_TIMEOUT_MS = 5000


def get_connection() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("db not initialized; call init_db() first")
    return _conn


def open_database(path: str) -> sqlite3.Connection:
    """Открыть базу и сделать её общим соединением процесса."""
    global _conn
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _conn = sqlite3.connect(path, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    with lock:
        _conn.execute("PRAGMA journal_mode=WAL")
        # Ждать освобождения базы, а не отказывать сразу. Внутри процесса
        # доступ и так выстроен в очередь общим замком, но к файлу ходит ещё
        # один процесс: ежедневный VACUUM INTO из scripts/ops/redpen-db-backup
        # запускается через docker exec. Без busy_timeout совпадение по времени
        # означает мгновенное «database is locked» вместо короткого ожидания.
        _conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return _conn


def is_open() -> bool:
    return _conn is not None


def close() -> None:
    """Закрыть общее соединение, если оно открыто."""
    global _conn
    if _conn is not None:
        _conn.close()
    _conn = None
