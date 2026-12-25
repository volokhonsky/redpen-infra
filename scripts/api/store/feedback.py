"""Оценки и рабочие комментарии участников. В статику не попадают никогда."""

import sqlite3
from typing import Any, Dict, List, Optional

import rating_scales
from store import connection


# Ревью-подсистема (кворум рецензентов) была отсюда удалена 2026-08-21:
# код существовал с этапа 3, но не был подключён ни к API, ни к кабинету,
# ни к тестам. Восстановить можно из git: scripts/api/db.py до этой даты.
# В DDL init_db таблицы нет; remark_reviews может существовать только в базе,
# приехавшей из-под старого имени с непустым annotation_reviews — см.
# rename_legacy_to_remarks().

# ===== ОЦЕНКИ =====
#
# Одна оценка на (замечание, шкала, участник). Повторная оценка перезаписывает
# прежнюю: журнала изменения оценок нет сознательно — история «было 2, стало 4»
# удвоила бы объём без ясного применения. Если она понадобится, это отдельная
# работа, а не побочный эффект этой.


def _rating_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "docId": row["doc_id"],
        "pageNum": row["page_num"],
        "remarkId": row["remark_id"],
        "scale": row["scale"],
        "value": row["value"],
        "raterId": row["rater_id"],
        "raterName": row["rater_name"] if "rater_name" in row.keys() else None,
        "note": row["note"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def set_rating(doc_id: str, page_num: str, remark_id: str, scale: str, value: int,
               rater_id: int, note: Optional[str] = None) -> Dict[str, Any]:
    """Поставить или изменить свою оценку. Значения нормализует вызывающий
    (rating_scales), сюда приходят уже проверенные."""
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        conn.execute(
            """
            INSERT INTO remark_ratings
              (doc_id, page_num, remark_id, scale, value, rater_id, note,
               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id, page_num, remark_id, scale, rater_id) DO UPDATE SET
              value = excluded.value,
              note = excluded.note,
              updated_at = excluded.updated_at
            """,
            (doc_id, page_num, remark_id, scale, value, rater_id, note, now, now),
        )
        row = conn.execute(
            """
            SELECT r.*, u.display_name AS rater_name
            FROM remark_ratings r
            LEFT JOIN users u ON u.id = r.rater_id
            WHERE r.doc_id = ? AND r.page_num = ? AND r.remark_id = ?
              AND r.scale = ? AND r.rater_id = ?
            """,
            (doc_id, page_num, remark_id, scale, rater_id),
        ).fetchone()
        conn.commit()
    return _rating_row_to_dict(row)


def clear_rating(doc_id: str, page_num: str, remark_id: str, scale: str,
                 rater_id: int) -> bool:
    """Снять свою оценку. False — её и не было."""
    conn = connection.get_connection()
    with connection.lock:
        cur = conn.execute(
            "DELETE FROM remark_ratings WHERE doc_id = ? AND page_num = ? "
            "AND remark_id = ? AND scale = ? AND rater_id = ?",
            (doc_id, page_num, remark_id, scale, rater_id),
        )
        conn.commit()
    return cur.rowcount > 0


def list_ratings(doc_id: str, page_num: str, remark_id: str) -> List[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            """
            SELECT r.*, u.display_name AS rater_name
            FROM remark_ratings r
            LEFT JOIN users u ON u.id = r.rater_id
            WHERE r.doc_id = ? AND r.page_num = ? AND r.remark_id = ?
            ORDER BY r.scale, r.id
            """,
            (doc_id, page_num, remark_id),
        ).fetchall()
    return [_rating_row_to_dict(row) for row in rows]


def summarize_ratings(doc_id: str, page_num: str, remark_id: str,
                      rater_id: Optional[int] = None) -> Dict[str, Any]:
    """Сводка по шкалам: среднее, число оценивших и оценка спрашивающего.

    Среднее округляется до одного знака — большая точность на трёх оценках
    была бы обманом.
    """
    ratings = list_ratings(doc_id, page_num, remark_id)
    by_scale: Dict[str, Dict[str, Any]] = {}
    for scale in rating_scales.names():
        values = [r["value"] for r in ratings if r["scale"] == scale]
        mine = next((r for r in ratings
                     if r["scale"] == scale and r["raterId"] == rater_id), None)
        by_scale[scale] = {
            "scale": scale,
            "count": len(values),
            "average": round(sum(values) / len(values), 1) if values else None,
            "mine": mine["value"] if mine else None,
            "myNote": mine["note"] if mine else None,
        }
    return by_scale


# ===== КОММЕНТАРИИ УЧАСТНИКОВ =====
#
# Рабочее обсуждение замечания. Внутренние: в статику не рендерятся и через
# читательские маршруты не отдаются. Свободный текст — единственное место в
# системе, куда участник может вписать личные данные по своей воле
# (docs/anonymity-model.md).

#: Комментарий — обсуждение, а не второй текст замечания, но и не однострочное
#: резюме правки: разбор источника занимает абзац-другой.
MAX_NOTE_BODY = 4000

#: Чем заменяется тело удалённого комментария. Мягкое удаление сохраняет строку
#: ради связности треда, но «удалить» должно означать удалить.
DELETED_NOTE_BODY = ""


class NoteError(ValueError):
    """Некорректный комментарий: пустой, слишком длинный или ответ на ответ."""


def normalize_note_body(raw: Any) -> str:
    body = str(raw or "").strip()
    if not body:
        raise NoteError("body must not be empty")
    if len(body) > MAX_NOTE_BODY:
        raise NoteError(f"body must be at most {MAX_NOTE_BODY} characters")
    return body


def _note_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    deleted = row["deleted_at"] is not None
    return {
        "id": row["id"],
        "docId": row["doc_id"],
        "pageNum": row["page_num"],
        "remarkId": row["remark_id"],
        "authorId": row["author_id"],
        "authorName": row["author_name"] if "author_name" in row.keys() else None,
        "body": row["body"],
        "parentId": row["parent_id"],
        "resolved": row["resolved_at"] is not None,
        "resolvedAt": row["resolved_at"],
        "resolvedBy": row["resolved_by"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "deleted": deleted,
    }


def add_note(doc_id: str, page_num: str, remark_id: str, author_id: int, body: str,
             parent_id: Optional[int] = None) -> Dict[str, Any]:
    """Добавить комментарий или ответ на него.

    Тред ровно в один уровень: ответить можно только на корневой комментарий.
    Глубже дерево пришлось бы рендерить рекурсивно, а обсуждение одного
    замечания в такой глубине не нуждается.
    """
    body = normalize_note_body(body)
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        if parent_id is not None:
            parent = conn.execute(
                "SELECT id, parent_id, doc_id, page_num, remark_id, deleted_at "
                "FROM remark_notes WHERE id = ?",
                (parent_id,),
            ).fetchone()
            if parent is None:
                raise NoteError("parent note not found")
            if parent["parent_id"] is not None:
                raise NoteError("replies are one level deep: reply to the root note")
            if (parent["doc_id"], parent["page_num"], parent["remark_id"]) != \
                    (doc_id, page_num, remark_id):
                raise NoteError("parent note belongs to another remark")
            if parent["deleted_at"] is not None:
                raise NoteError("cannot reply to a deleted note")
        cur = conn.execute(
            """
            INSERT INTO remark_notes
              (doc_id, page_num, remark_id, author_id, body, parent_id,
               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (doc_id, page_num, remark_id, author_id, body, parent_id, now, now),
        )
        row = conn.execute(
            "SELECT n.*, u.display_name AS author_name FROM remark_notes n "
            "LEFT JOIN users u ON u.id = n.author_id WHERE n.id = ?",
            (cur.lastrowid,),
        ).fetchone()
        conn.commit()
    return _note_row_to_dict(row)


def get_note(note_id: int) -> Optional[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            "SELECT n.*, u.display_name AS author_name FROM remark_notes n "
            "LEFT JOIN users u ON u.id = n.author_id WHERE n.id = ?",
            (note_id,),
        ).fetchone()
    return _note_row_to_dict(row) if row is not None else None


def list_notes(doc_id: str, page_num: str, remark_id: str,
               include_deleted: bool = False) -> List[Dict[str, Any]]:
    """Комментарии замечания в порядке записи: корни и ответы вперемешку,
    связь — через parentId. Порядок по id, а не по дате: метки времени огрублены
    до дня (docs/anonymity-model.md), и сортировать по ним нечем."""
    conn = connection.get_connection()
    where = "n.doc_id = ? AND n.page_num = ? AND n.remark_id = ?"
    if not include_deleted:
        where += " AND n.deleted_at IS NULL"
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT n.*, u.display_name AS author_name
            FROM remark_notes n
            LEFT JOIN users u ON u.id = n.author_id
            WHERE {where}
            ORDER BY n.id
            """,
            (doc_id, page_num, remark_id),
        ).fetchall()
    return [_note_row_to_dict(row) for row in rows]


def count_open_notes(doc_id: str, page_num: str, remark_id: str) -> int:
    """Сколько нерешённых тредов у замечания. Считаются корни: ответ закрывать
    отдельно не нужно, тред решается целиком."""
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM remark_notes "
            "WHERE doc_id = ? AND page_num = ? AND remark_id = ? "
            "AND parent_id IS NULL AND deleted_at IS NULL AND resolved_at IS NULL",
            (doc_id, page_num, remark_id),
        ).fetchone()
    return row["n"]


def edit_note(note_id: int, body: str) -> Optional[Dict[str, Any]]:
    """Поправить текст комментария. Права проверяет вызывающий."""
    body = normalize_note_body(body)
    conn = connection.get_connection()
    with connection.lock:
        cur = conn.execute(
            "UPDATE remark_notes SET body = ?, updated_at = ? "
            "WHERE id = ? AND deleted_at IS NULL",
            (body, connection.now_iso(), note_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        return None
    return get_note(note_id)


def resolve_note(note_id: int, resolved: bool, actor_id: int) -> Optional[Dict[str, Any]]:
    """Пометить тред решённым или снова открыть. Только корень треда."""
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            "SELECT parent_id, deleted_at FROM remark_notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        if row is None or row["deleted_at"] is not None:
            return None
        if row["parent_id"] is not None:
            raise NoteError("only the root note of a thread can be resolved")
        conn.execute(
            "UPDATE remark_notes SET resolved_at = ?, resolved_by = ?, updated_at = ? "
            "WHERE id = ?",
            (connection.now_iso() if resolved else None,
             actor_id if resolved else None,
             connection.now_iso(), note_id),
        )
        conn.commit()
    return get_note(note_id)


def delete_note(note_id: int) -> Optional[Dict[str, Any]]:
    """Мягко удалить комментарий: строка остаётся ради связности треда, тело
    затирается. Права проверяет вызывающий."""
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        cur = conn.execute(
            "UPDATE remark_notes SET deleted_at = ?, updated_at = ?, body = ? "
            "WHERE id = ? AND deleted_at IS NULL",
            (now, now, DELETED_NOTE_BODY, note_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        return None
    return get_note(note_id)
