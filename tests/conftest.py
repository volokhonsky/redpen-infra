"""
Shared pytest configuration for the RedPen test suite.

This module runs before any test module is imported, so it is the right place
to point the API at throwaway log/publish directories. ``scripts/api`` reads
``LOG_DIR`` and ``PUBLISH_DIR`` from the environment at import time (via
``config.py``), therefore these must be set here rather than inside a fixture.
"""

import importlib.util
import os
import sys
import tempfile

import pytest

# Без этих пакетов тридцать с лишним файлов тестов API пропускались молча, а
# прогон заканчивался зелёным: 227 тестов вместо восьмисот. Лучше отказ.
_MISSING = [name for name in ("fastapi", "httpx", "jinja2")
            if importlib.util.find_spec(name) is None]


def pytest_configure(config):
    if _MISSING:
        raise pytest.UsageError(
            "не установлены пакеты: " + ", ".join(_MISSING) + ". Без них тесты API "
            "не запустятся. Поставьте: pip install -r tests/requirements.txt "
            "(или запускайте из .venv: .venv/bin/python -m pytest)")


# Repository root (this file lives in <root>/tests).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Make the pure-Python modules importable without installing the package.
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "scripts", "api"))
sys.path.append(os.path.join(ROOT, "scripts", "ops"))

# Isolate all API side effects (inbox files, page writes, log files) into a
# temporary directory so tests never touch real data or require /app to exist.
_TMP_ROOT = tempfile.mkdtemp(prefix="redpen_pytest_")
os.environ.setdefault("LOG_DIR", os.path.join(_TMP_ROOT, "logs"))
os.environ.setdefault("DB_PATH", os.path.join(_TMP_ROOT, "db", "redpen.db"))
os.environ.setdefault("PUBLISH_DIR", os.path.join(_TMP_ROOT, "public"))
# Keep CORS permissive for tests unless the environment says otherwise.
os.environ.setdefault("CORS_ALLOW_ORIGINS", "*")
# TestClient talks over plain http; a Secure cookie would be dropped.
os.environ.setdefault("COOKIE_SECURE", "false")
# Опознание участников требует перца (см. docs/anonymity-model.md); без него
# вход через Google отвечает 503, что для тестов равносильно «выключено».
os.environ.setdefault("IDENTITY_PEPPER", "pytest-pepper")
# Ограничение частоты выключено: тесты шлют сотни запросов «с одного адреса», и
# защита от залива честно приняла бы их за залив. Сам ограничитель проверяется
# в tests/test_ratelimit.py на собственных вёдрах.
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "0")
os.environ.setdefault("RATE_LIMIT_AUTH_PER_MINUTE", "0")


@pytest.fixture(autouse=True)
def _ensure_db_initialized():
    """
    scripts/api/db.py needs init_db() called once before any query. main.py
    normally does this from a FastAPI startup hook, but plenty of tests use a
    bare ``TestClient(main.app)`` (no ``with`` block), which never runs
    startup. Idempotent and cheap, so just make sure it's ready before every
    test regardless of who closed the connection last.
    """
    import db

    if not db.is_open():
        db.init_db()


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """Своя пустая база на тест. Отдаёт путь к файлу.

    Подключать на весь файл: `pytestmark = pytest.mark.usefixtures("fresh_db")`."""
    import config
    import db

    path = os.path.join(tmp_path, "redpen.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "BOOTSTRAP_INVITE_CODE", "")
    db.close()
    db.init_db()
    yield path
    db.close()
