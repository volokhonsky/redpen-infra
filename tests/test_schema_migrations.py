"""Журнал миграций: каждая выполняется один раз, упавшая повторяется."""
import sqlite3

import pytest

import db
from store import migrations


def _names(conn):
    return [r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY rowid")]


def test_every_migration_is_recorded_and_not_repeated(fresh_db, monkeypatch):
    expected = [name for name, _ in migrations.BEFORE_DDL + migrations.AFTER_DDL]
    assert _names(db.get_connection()) == expected
    assert len(set(expected)) == len(expected)

    def explode(conn):
        raise AssertionError("миграция выполнена повторно")
    for phase in ("BEFORE_DDL", "AFTER_DDL"):
        monkeypatch.setattr(migrations, phase,
                            [(name, explode) for name, _ in getattr(migrations, phase)])
    db.close()
    db.init_db()
    assert _names(db.get_connection()) == expected


def test_database_without_the_journal_gets_one_and_keeps_its_data(fresh_db):
    """Так выглядит первый старт на проде: схема новая, журнала ещё нет."""
    db.upsert_remark_db("d", "006", "a1", "major", "текст", action="create", tags=["x"])
    before = db.get_remark("d", "006", "a1")
    db.get_connection().execute("DROP TABLE schema_migrations")
    db.close()
    db.init_db()
    assert db.get_remark("d", "006", "a1") == before
    assert len(_names(db.get_connection())) == 7


def test_failed_migration_keeps_the_previous_ones_and_is_retried(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "m.db"))
    attempts = []

    def flaky(c):
        attempts.append(1)
        c.execute("INSERT INTO t VALUES (1)")
        if len(attempts) == 1:
            raise RuntimeError("сбой")

    steps = [("a", lambda c: c.execute("CREATE TABLE t (x)")), ("b", flaky)]
    with pytest.raises(RuntimeError):
        migrations.apply(conn, steps)
    conn.rollback()
    assert _names(conn) == ["a"]
    migrations.apply(conn, steps)
    assert _names(conn) == ["a", "b"]
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 1
