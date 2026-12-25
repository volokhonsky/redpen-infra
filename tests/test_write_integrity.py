"""Целостность записи: дефекты, найденные ревизией 2026-12.

Каждый тест воспроизводит один дефект из docs/refactoring-plan-2026-12.md
(раздел 2). До исправления все они падали.
"""
import json
import os
import sqlite3
import threading

import pytest

pytest.importorskip("fastapi")

import config  # noqa: E402
import db  # noqa: E402
import page_html  # noqa: E402
import publisher  # noqa: E402
from tests import _auth_helpers as auth  # noqa: E402

DOC = "doc"


@pytest.fixture
def base(tmp_path, monkeypatch):
    if db._conn is not None:
        db._conn.close()
        db._conn = None
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "redpen.db"))
    monkeypatch.setattr(config, "PUBLISH_DIR", str(tmp_path / "public"))
    monkeypatch.setattr(config, "GOOGLE_CLIENT_ID", "test-client-id")
    db.init_db()
    yield tmp_path
    db._conn.close()
    db._conn = None


@pytest.fixture
def editor(base, monkeypatch):
    return auth.login(monkeypatch, "sub-editor", role="admin")


def _row(remark_id):
    row = db.get_connection().execute(
        "SELECT * FROM remarks WHERE remark_id = ?", (remark_id,)).fetchone()
    return dict(row) if row else None


def _put(client, remark_id, text, page="009", **extra):
    return client.put(f"/api/editor/{DOC}/{page}/{remark_id}",
                      json=dict({"kind": "major", "text": text}, **extra))


# --- Д1: сбой посреди сохранения -------------------------------------------

def test_failed_save_leaves_nothing_for_the_next_commit(base, monkeypatch):
    real = db._insert_history

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "_insert_history", boom)
    with pytest.raises(RuntimeError):
        db.upsert_remark_db(DOC, "006", "half", "major", "текст")
    monkeypatch.setattr(db, "_insert_history", real)
    db.upsert_remark_db(DOC, "007", "other", "major", "текст")

    other = sqlite3.connect(config.DB_PATH)
    try:
        ids = [r[0] for r in other.execute("SELECT remark_id FROM remarks")]
    finally:
        other.close()
    assert ids == ["other"]


# --- Д2: одновременная публикация одной страницы ----------------------------

def test_slow_publication_cannot_overwrite_a_newer_one(base, monkeypatch):
    db.upsert_remark_db(DOC, "010", "g", "major", "старый")
    real = publisher._atomic_write_json
    first_rendered, release = threading.Event(), threading.Event()

    def slow_first(target, rendered):
        if not first_rendered.is_set():
            first_rendered.set()
            release.wait(5)
        return real(target, rendered)

    monkeypatch.setattr(publisher, "_atomic_write_json", slow_first)
    one = threading.Thread(target=publisher.publish_page, args=(DOC, "010"))
    one.start()
    assert first_rendered.wait(5)
    db.upsert_remark_db(DOC, "010", "g", "major", "новый")
    two = threading.Thread(target=publisher.publish_page, args=(DOC, "010"))
    two.start()
    two.join(0.3)  # без замка вторая публикация успевает закончиться здесь
    release.set()
    one.join(5)
    two.join(5)

    with open(publisher._page_file_path(DOC, "010"), encoding="utf-8") as f:
        assert json.load(f)[0]["text"] == "новый"


def test_reader_page_is_replaced_atomically(tmp_path, monkeypatch):
    """Сбой на записи не должен оставлять читателю обрезанную страницу."""
    path = tmp_path / "index.html"
    path.write_text("целая старая страница", encoding="utf-8")

    def fail(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        page_html._write_page_preserving_stamp(str(path), "новая страница")
    assert path.read_text(encoding="utf-8") == "целая старая страница"
    assert [p.name for p in tmp_path.iterdir()] == ["index.html"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root пишет в любой каталог")
def test_page_in_a_read_only_directory_is_written_in_place(tmp_path):
    """Права оглавления на проде: файл принадлежит API, каталог книги — root."""
    path = tmp_path / "index.html"
    path.write_text("старое", encoding="utf-8")
    tmp_path.chmod(0o555)
    try:
        assert page_html._write_page_preserving_stamp(str(path), "новое") is True
    finally:
        tmp_path.chmod(0o755)
    assert path.read_text(encoding="utf-8") == "новое"


def test_reader_page_stays_readable_for_nginx(tmp_path):
    path = tmp_path / "index.html"
    page_html._write_page_preserving_stamp(str(path), "страница")
    assert oct(path.stat().st_mode & 0o777) == "0o644"


# --- Д3: одновременная правка черновика --------------------------------------

def test_second_edit_of_the_same_draft_revision_conflicts(editor):
    assert _put(editor, "dr", "v0", status="draft").status_code == 200
    card = editor.get(f"/api/remarks/{DOC}/009/dr").json()
    assert card["revNo"] == 1

    first = _put(editor, "dr", "правка А", baseRevNo=1)
    assert first.status_code == 200
    assert first.json()["revNo"] == 2
    second = _put(editor, "dr", "правка Б", baseRevNo=1)
    assert second.status_code == 409
    assert second.json()["revNo"] == 2
    assert _row("dr")["text"] == "правка А"


def test_editor_page_carries_revision_numbers(editor):
    _put(editor, "pub", "опубликовано")
    _put(editor, "dr", "черновик", status="draft")
    _put(editor, "dr", "черновик 2", status="draft")
    data = editor.get(f"/api/editor/{DOC}/009").json()
    assert {r["id"]: r["revNo"] for r in data["remarks"]} == {"pub": 1, "dr": 2}


def test_missing_base_revision_is_still_accepted(editor):
    """Открытые вкладки со старым JS `baseRevNo` не присылают."""
    _put(editor, "dr", "v0", status="draft")
    assert _put(editor, "dr", "v1").status_code == 200


@pytest.mark.parametrize("bad", ["1", 1.5, True, -1])
def test_malformed_base_revision_is_rejected(editor, bad):
    _put(editor, "dr", "v0", status="draft")
    assert _put(editor, "dr", "v1", baseRevNo=bad).status_code == 400


def test_base_revision_of_a_purged_remark_conflicts(editor):
    _put(editor, "gone", "v0", status="draft")
    assert editor.delete(f"/api/editor/{DOC}/009/gone/purge").status_code == 200
    assert _put(editor, "gone", "v1", baseRevNo=1).status_code == 409
    assert _row("gone") is None


# --- Д4, Д5: откат ----------------------------------------------------------

def _revert(client, remark_id, index):
    """Откатить к ревизии: index=0 — самая старая."""
    items = sorted(db.list_history(remark_id=remark_id), key=lambda h: h["id"])
    return client.post(f"/api/history/{items[index]['id']}/revert")


def test_revert_restores_category_source(editor):
    db.upsert_remark_db(DOC, "006", "r", "major", "t1")
    db.upsert_remark_db(DOC, "006", "r", "major", "t2")
    assert _revert(editor, "r", 0).status_code == 200
    row = _row("r")
    assert (row["text"], row["category_source"], row["category_set_by"]) == \
        ("t1", "default", None)


def test_revert_undoes_a_human_category_decision(editor):
    db.upsert_remark_db(DOC, "006", "r", "major", "t", category="omission",
                        category_source="agent")
    editor.patch(f"/api/editor/{DOC}/006/r/category", json={"category": "other"})
    assert _row("r")["category_source"] == "human"
    _revert(editor, "r", 0)
    assert (_row("r")["category"], _row("r")["category_source"]) == ("omission", "agent")


def test_revert_to_a_snapshot_without_source_does_not_invent_a_human(editor):
    """Снимки, записанные до появления category_source."""
    db.upsert_remark_db(DOC, "006", "r", "major", "t")
    conn = db.get_connection()
    conn.execute("UPDATE remark_history SET snapshot = ?", (json.dumps(
        {"annId": "r", "annType": "main", "text": "t0", "status": "draft",
         "category": "omission"}),))
    conn.commit()
    assert _revert(editor, "r", 0).status_code == 200
    assert (_row("r")["category"], _row("r")["category_source"]) == \
        ("omission", "tags-backfill")


def test_revert_to_a_legacy_deleted_snapshot_archives(editor):
    db.upsert_remark_db(DOC, "006", "r", "major", "t")
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO remark_history (doc_id, page_num, remark_id, action, snapshot,"
        " created_at, rev_no) VALUES (?, '006', 'r', 'delete', ?, '2025', 2)",
        (DOC, json.dumps({"annId": "r", "annType": "main", "text": "t",
                          "status": "deleted"})))
    conn.commit()
    assert _revert(editor, "r", 1).status_code == 200
    assert _row("r")["status"] == "archived"
    assert editor.get("/api/remarks").json()["items"] == []


# --- Д6: «удалить навсегда» ---------------------------------------------------

def test_purge_cannot_be_reverted(editor):
    db.upsert_remark_db(DOC, "008", "p", "major", "секрет")
    assert editor.delete(f"/api/editor/{DOC}/008/p/purge").status_code == 200
    assert _revert(editor, "p", 0).status_code == 409
    assert _row("p") is None


# --- Д7: id из адреса ---------------------------------------------------------

def test_new_remark_id_from_the_address_is_validated(editor):
    assert _put(editor, "%D1%8F%20%3Cb%3E", "x").status_code == 400
    assert _put(editor, "a" * 500, "x").status_code == 400
    assert _put(editor, "ann-page7-2", "x").status_code == 200


def test_existing_remark_with_an_odd_id_stays_editable(editor):
    """Проверка не должна запереть строку, заведённую до неё."""
    db.upsert_remark_db(DOC, "009", "старый id", "major", "t")
    assert _put(editor, "%D1%81%D1%82%D0%B0%D1%80%D1%8B%D0%B9%20id", "t2").status_code == 200
