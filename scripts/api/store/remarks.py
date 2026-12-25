"""Замечания: чтение, запись, статусы, списки, сводка."""

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

import annotation_categories
from store import connection, remark_tags, revisions, sections, survey


# ===== Annotations (stage 2: SQLite is the canonical store) =====


def _remark_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "rowidPk": row["rowid_pk"],
        "remarkId": row["remark_id"],
        "docId": row["doc_id"],
        "pageNum": row["page_num"],
        "kind": row["kind"],
        "text": row["text"],
        "coordX": row["coord_x"],
        "coordY": row["coord_y"],
        "status": row["status"],
        "category": row["category"],
        "categorySource": row["category_source"],
        "categorySetBy": row["category_set_by"],
        "authorId": row["author_id"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _attach_tags(conn: sqlite3.Connection, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add a "tags" list to each remark dict, in one query. Caller holds lock."""
    by_pk = remark_tags.read_tags_batch(conn, [item["rowidPk"] for item in items])
    for item in items:
        item["tags"] = by_pk.get(item["rowidPk"], [])
    return items


def list_page_remarks(doc_id: str, page_num: str, include_archived: bool = False) -> List[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        if include_archived:
            rows = conn.execute(
                "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? ORDER BY rowid_pk",
                (doc_id, page_num),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND status = 'published' ORDER BY rowid_pk",
                (doc_id, page_num),
            ).fetchall()
        return _attach_tags(conn, [_remark_row_to_dict(row) for row in rows])


def list_page_drafts(doc_id: str, page_num: str) -> List[Dict[str, Any]]:
    """Draft (status='draft') remarks for a page, in insertion order. The
    publisher renders them into the same page_<NNN>.json as the published ones,
    each carrying the derived "draft" tag; the viewer filters them out unless
    the URL asks for them (?showDrafts=1 / ?tags=draft)."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND status = 'draft' ORDER BY rowid_pk",
            (doc_id, page_num),
        ).fetchall()
        return _attach_tags(conn, [_remark_row_to_dict(row) for row in rows])


def get_remark(doc_id: str, page_num: str, remark_id: str,
               with_pool: bool = False) -> Optional[Dict[str, Any]]:
    """Одно замечание. `with_pool` — по требованию, а не всегда: эту функцию
    зовут и импорт, и бэкфилл, и проверки существования, которым лишний запрос
    в пул ни к чему, а сведения о нём — тем более."""
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
        if row is None:
            return None
        items = _attach_tags(conn, [_remark_row_to_dict(row)])
        if with_pool:
            survey.attach_pool(conn, items)
        return items[0]


def upsert_remark_db(
    doc_id: str,
    page_num: str,
    remark_id: str,
    kind: str,
    text: str,
    coord_x: Optional[int] = None,
    coord_y: Optional[int] = None,
    status: str = "published",
    author_id: Optional[int] = None,
    action: str = "update",
    tags: Optional[List[str]] = None,
    category: Optional[str] = None,
    category_source: Optional[str] = None,
    summary: Optional[str] = None,
    agent_run_id: Optional[int] = None,
    base_rev_no: Optional[int] = None,
    category_set_by: Optional[int] = None,
) -> Dict[str, Any]:
    """Insert or update a remark by (doc_id, page_num, remark_id) and record
    the resulting state in remark_history, in the same transaction.

    `kind` принимается и в прежних именах (main/comment): импорт старых
    выгрузок и бэкапов идёт сюда напрямую, и нормализация здесь — гарантия, что
    после переименования в таблице не заведётся ни одной старой строки, чей бы
    вызов её ни принёс.

    `tags` is deliberately outside the column upsert: None means "leave the tag
    set alone", [] means "clear it". That way callers that predate tags
    (import_remarks.py, the editor's PUT, history revert) cannot wipe them
    just by not mentioning them.

    `category` follows the same rule for the same reason: None means "leave it
    alone", so a caller that predates categories cannot silently reset an
    remark to 'other'. A brand-new row gets the column default ('other')
    when the caller says nothing.

    `category_source` moves only together with an explicit `category`: leaving the
    category alone must not silently promote a guess to 'human'. Passing a
    category without a source means a human set it (that is the editor's path);
    CLI backfills name 'tags-backfill' or 'agent' for themselves.

    `category_set_by` нужен только откату: он возвращает прежнее решение вместе
    с тем, кто его принял, а если это неизвестно — оставляет колонку пустой.
    Во всех остальных случаях туда подставляется author_id.

    `base_rev_no` — номер ревизии, от которой отталкивался клиент. Если голова
    уже другая, бросается RevisionConflict и не пишется ничего. Проверка стоит
    здесь, под тем же замком, что и запись: иначе между ними проходила бы чужая
    правка."""
    kind = revisions.LEGACY_KINDS.get(kind, kind)
    conn = connection.get_connection()
    now = connection.now_iso()
    if tags is not None:
        tags = remark_tags.normalize_tags(tags)
    if category is not None:
        category = annotation_categories.normalize_category(category)
        category_source = remark_tags.normalize_category_source(category_source)
    elif category_source is not None:
        raise ValueError("category_source without category: the source of a category "
                         "that is not being set has no meaning")
    if category is None:
        category_set_by = None
    elif category_set_by is None and action != "revert":
        category_set_by = author_id
    with connection.lock:
        if base_rev_no is not None:
            current = revisions.head_rev_no_in(conn, doc_id, page_num, remark_id)
            if current != base_rev_no:
                raise revisions.RevisionConflict(current)
        conn.execute(
            """
            INSERT INTO remarks
              (remark_id, doc_id, page_num, kind, text, coord_x, coord_y, status, category,
               category_source, category_set_by, author_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id, page_num, remark_id) DO UPDATE SET
              kind = excluded.kind,
              text = excluded.text,
              coord_x = excluded.coord_x,
              coord_y = excluded.coord_y,
              status = excluded.status,
              -- NULL в параметре означает «не трогать»: COALESCE оставляет то,
              -- что уже стоит в строке.
              category = COALESCE(?, remarks.category),
              -- Источник и «кто назначил» едут только вместе с явной категорией:
              -- обычное сохранение текста не должно превращать догадку в решение
              -- человека.
              category_source = CASE WHEN ? IS NULL THEN remarks.category_source
                                     ELSE excluded.category_source END,
              category_set_by = CASE WHEN ? IS NULL THEN remarks.category_set_by
                                     ELSE excluded.category_set_by END,
              author_id = excluded.author_id,
              updated_at = excluded.updated_at
            """,
            (remark_id, doc_id, page_num, kind, text, coord_x, coord_y, status,
             category or annotation_categories.DEFAULT_CATEGORY,
             category_source or remark_tags.DEFAULT_CATEGORY_SOURCE,
             category_set_by,
             author_id, now, now,
             category, category, category),
        )
        row = conn.execute(
            "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
        ann = _remark_row_to_dict(row)
        if tags is not None:
            remark_tags.set_tags(conn, ann["rowidPk"], tags)
        ann["tags"] = remark_tags.read_tags(conn, ann["rowidPk"])
        revisions.insert_history(conn, doc_id, page_num, remark_id, action, ann, author_id,
                        summary=summary, agent_run_id=agent_run_id)
        # Уже после записи снимка: номер ревизии в сам снимок не входит.
        ann["revNo"] = revisions.head_rev_no_in(conn, doc_id, page_num, remark_id)
        conn.commit()
    return ann


def archive_remark(doc_id: str, page_num: str, remark_id: str,
                   author_id: Optional[int] = None,
                   summary: Optional[str] = None,
                   agent_run_id: Optional[int] = None) -> bool:
    """Убрать замечание в архив (status='archived') и записать ревизию.

    Обратимо: вернуть замечание из архива можно узким `set_status_db`
    (`PATCH .../status`), diff подпишет переход `restore`. Возвращает False,
    если замечания нет или оно уже в архиве.
    """
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        row = conn.execute(
            "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
        if row is None or row["status"] == "archived":
            return False
        conn.execute(
            "UPDATE remarks SET status = 'archived', updated_at = ? WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (now, doc_id, page_num, remark_id),
        )
        row = conn.execute(
            "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
        ann = _remark_row_to_dict(row)
        ann["tags"] = remark_tags.read_tags(conn, ann["rowidPk"])
        # agent_run_id — чтобы архивация, сделанная агентом, привязывалась к
        # прогону так же, как правка: иначе «откатить прогон целиком» её не
        # увидит.
        revisions.insert_history(conn, doc_id, page_num, remark_id, "archive", ann, author_id,
                        summary=summary, agent_run_id=agent_run_id)
        conn.commit()
    return True


def purge_remark(doc_id: str, page_num: str, remark_id: str,
                 author_id: Optional[int],
                 summary: Optional[str] = None) -> bool:
    """Стереть замечание навсегда: строку `remarks`, все связанные данные и всю
    историю правок. Остаётся ровно одна запись в журнале — `action='purge'`:
    кто и когда стёр, плюс снимок головы на момент удаления.

    Необратимо. Применимо при любом статусе — и к архивному, и к живому
    замечанию (в последнем случае вызывающий обязан перепубликовать страницу).
    Возвращает False, если замечания нет.

    Всё одной транзакцией под `lock`. Связанные таблицы вычищаются явно:
    `PRAGMA foreign_keys` на рабочем соединении не включён (см. get_connection),
    на `ON DELETE CASCADE` у `remark_tags` полагаться нельзя, а у оценок,
    комментариев, пула и ответов опроса внешнего ключа к `remarks` нет вовсе.
    """
    conn = connection.get_connection()
    with connection.lock:
        head = _head_snapshot(conn, doc_id, page_num, remark_id)
        if head is None:
            return False
        remark_pk = head["rowidPk"]
        max_rev = revisions.head_rev_no_in(conn, doc_id, page_num, remark_id)

        conn.execute("DELETE FROM remark_tags WHERE remark_pk = ?", (remark_pk,))
        for table in ("remark_ratings", "remark_notes", "rating_pool",
                      "survey_answers"):
            conn.execute(
                f"DELETE FROM {table} WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
                (doc_id, page_num, remark_id),
            )
        conn.execute(
            "DELETE FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        )
        conn.execute(
            "DELETE FROM remark_history WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        )
        # Прямой INSERT, а не insert_history: тот считает rev_no и дифф от
        # предыдущей ревизии, которой уже нет.
        conn.execute(
            """
            INSERT INTO remark_history
              (doc_id, page_num, remark_id, action, snapshot, author_id, created_at,
               rev_no, parent_rev_id, agent_run_id, summary, changes)
            VALUES (?, ?, ?, 'purge', ?, ?, ?, ?, NULL, NULL, ?, ?)
            """,
            (doc_id, page_num, remark_id,
             json.dumps(head, ensure_ascii=False), author_id, connection.now_iso(),
             max_rev + 1, summary,
             json.dumps(["purge"], ensure_ascii=False)),
        )
        conn.commit()
    return True


def _head_snapshot(conn: sqlite3.Connection, doc_id: str, page_num: str,
                   remark_id: str) -> Optional[Dict[str, Any]]:
    """Снимок текущего состояния замечания. Вызывающий держит lock."""
    row = conn.execute(
        "SELECT * FROM remarks WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
        (doc_id, page_num, remark_id),
    ).fetchone()
    if row is None:
        return None
    ann = _remark_row_to_dict(row)
    ann["tags"] = remark_tags.read_tags(conn, ann["rowidPk"])
    return ann


# Узкие операции ниже существуют отдельно от upsert_remark_db по двум причинам.
# Во-первых, upsert перечисляет все изменяемые колонки, и вызывающий, которому
# нужна одна, вынужден присылать всё замечание целиком. Во-вторых, upsert
# переписывает author_id на того, кто сохраняет: для правки текста это верно, а
# для публикации чужого черновика или смены его категории — нет, чужая работа не
# должна менять авторство. Кто принял решение о категории, помнит category_set_by.

def _set_field_db(doc_id: str, page_num: str, remark_id: str, apply,
                  action: str = "update", author_id: Optional[int] = None,
                  summary: Optional[str] = None,
                  agent_run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Общий каркас узких правок: проверить, что замечание есть → применить
    изменение → перечитать голову → записать ревизию, всё в одной транзакции.

    `apply(conn, head, now)` вносит собственно правку; различаются три
    вызывающих только ею. Возврат None означает «замечания нет».
    """
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        head = _head_snapshot(conn, doc_id, page_num, remark_id)
        if head is None:
            return None
        apply(conn, head, now)
        ann = _head_snapshot(conn, doc_id, page_num, remark_id)
        revisions.insert_history(conn, doc_id, page_num, remark_id, action, ann, author_id,
                        summary=summary, agent_run_id=agent_run_id)
        conn.commit()
    return ann


def set_status_db(doc_id: str, page_num: str, remark_id: str, status: str,
                  author_id: Optional[int] = None, summary: Optional[str] = None,
                  agent_run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Сменить статус замечания и записать ревизию. None — замечания нет."""
    def apply(conn, head, now):
        conn.execute(
            "UPDATE remarks SET status = ?, updated_at = ? "
            "WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (status, now, doc_id, page_num, remark_id),
        )
    return _set_field_db(doc_id, page_num, remark_id, apply, author_id=author_id,
                         summary=summary, agent_run_id=agent_run_id)


def set_category_db(doc_id: str, page_num: str, remark_id: str,
                    category: Optional[str], category_source: Optional[str] = None,
                    author_id: Optional[int] = None, summary: Optional[str] = None,
                    action: str = "update",
                    agent_run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Сменить категорию и записать ревизию.

    `category=None` означает сброс в «Прочее» — здесь, в отличие от
    upsert_remark_db, None не может значить «не трогать»: смена категории —
    единственное, зачем эту функцию зовут.
    """
    norm_category = annotation_categories.normalize_category(category)
    norm_source = remark_tags.normalize_category_source(category_source)

    def apply(conn, head, now):
        conn.execute(
            "UPDATE remarks SET category = ?, category_source = ?, category_set_by = ?, "
            "updated_at = ? WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (norm_category, norm_source, author_id, now, doc_id, page_num, remark_id),
        )
    return _set_field_db(doc_id, page_num, remark_id, apply, action=action,
                         author_id=author_id, summary=summary, agent_run_id=agent_run_id)


def set_tags_db(doc_id: str, page_num: str, remark_id: str, tags: List[str],
                author_id: Optional[int] = None, summary: Optional[str] = None,
                agent_run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Заменить набор тегов и записать ревизию. Пустой список очищает теги."""
    norm_tags = remark_tags.normalize_tags(tags)

    def apply(conn, head, now):
        remark_tags.set_tags(conn, head["rowidPk"], norm_tags)
        conn.execute(
            "UPDATE remarks SET updated_at = ? "
            "WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (now, doc_id, page_num, remark_id),
        )
    return _set_field_db(doc_id, page_num, remark_id, apply, author_id=author_id,
                         summary=summary, agent_run_id=agent_run_id)


def list_pages(doc_id: Optional[str] = None) -> List[Tuple[str, str]]:
    """Distinct (doc_id, page_num) pairs that have at least one remark row
    (any status)."""
    conn = connection.get_connection()
    with connection.lock:
        if doc_id:
            rows = conn.execute(
                "SELECT DISTINCT doc_id, page_num FROM remarks WHERE doc_id = ? ORDER BY doc_id, page_num",
                (doc_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT doc_id, page_num FROM remarks ORDER BY doc_id, page_num"
            ).fetchall()
    return [(row["doc_id"], row["page_num"]) for row in rows]


def list_doc_ids() -> List[str]:
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute("SELECT DISTINCT doc_id FROM remarks ORDER BY doc_id").fetchall()
    return [row["doc_id"] for row in rows]


# ===== Cabinet (stage 3): filtered lists, history, stats =====


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _remark_filters(
    doc_id: Optional[str],
    page_num: Optional[str],
    kind: Optional[str],
    status: Optional[str],
    author_id: Optional[int],
    q: Optional[str],
    tag: Optional[str] = None,
    category: Optional[str] = None,
    category_source: Optional[str] = None,
    section_id: Optional[str] = None,
    in_pool: Optional[bool] = None,
    include_archived: bool = False,
    include_rejected: bool = False,
) -> Tuple[str, List[Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if doc_id is not None:
        clauses.append("a.doc_id = ?")
        params.append(doc_id)
    if page_num is not None:
        clauses.append("a.page_num = ?")
        params.append(page_num)
    if kind is not None:
        clauses.append("a.kind = ?")
        params.append(kind)
    if status is not None:
        clauses.append("a.status = ?")
        params.append(status)
    else:
        # Архив нигде не всплывает сам: увидеть его можно только явным
        # ?status=archived или ?includeArchived=true (вкладка «Архив»).
        # Отклонённые — так же: решение по ним принято, и в рабочих списках
        # они только мешают; ?status=rejected или ?includeRejected=true.
        if not include_archived:
            clauses.append("a.status != 'archived'")
        if not include_rejected:
            clauses.append("a.status != 'rejected'")
    if author_id is not None:
        clauses.append("a.author_id = ?")
        params.append(author_id)
    if q:
        clauses.append("a.text LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(q)}%")
    if category is not None:
        clauses.append("a.category = ?")
        params.append(annotation_categories.normalize_category(category))
    if category_source is not None:
        clauses.append("a.category_source = ?")
        params.append(remark_tags.normalize_category_source(category_source))
    if section_id is not None:
        # Параграф — это диапазон страниц, отдельной колонки у замечания нет:
        # связь выводится, а не хранится, иначе её пришлось бы чинить при
        # каждой правке манифеста.
        clauses.append(
            "EXISTS (SELECT 1 FROM sections s WHERE s.doc_id = a.doc_id "
            "AND s.section_id = ? AND " + sections.PAGE_IN_SECTION + ")"
        )
        params.append(section_id)
    if tag:
        # EXISTS rather than a JOIN, so count_remarks needs no DISTINCT.
        clauses.append(
            "EXISTS (SELECT 1 FROM remark_tags t WHERE t.remark_pk = a.rowid_pk AND t.tag = ?)"
        )
        params.append(tag.strip().lower())
    if in_pool is not None:
        # EXISTS/NOT EXISTS, а не JOIN: count_remarks иначе потребовал бы
        # DISTINCT — та же причина, что и у тегов выше.
        clauses.append(
            ("" if in_pool else "NOT ")
            + "EXISTS (SELECT 1 FROM rating_pool p WHERE p.doc_id = a.doc_id "
            "AND p.page_num = a.page_num AND p.remark_id = a.remark_id)"
        )
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def list_remarks(
    doc_id: Optional[str] = None,
    page_num: Optional[str] = None,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    author_id: Optional[int] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    tag: Optional[str] = None,
    category: Optional[str] = None,
    category_source: Optional[str] = None,
    section_id: Optional[str] = None,
    in_pool: Optional[bool] = None,
    with_pool: bool = False,
    include_archived: bool = False,
    include_rejected: bool = False,
) -> List[Dict[str, Any]]:
    """`with_pool` не включён по умолчанию: этой же выборкой пользуется
    отрисовка страницы редактора (GET /api/editor/...), которая соседствует с
    публикацией — там сведений о пуле быть не должно.

    `include_archived` и `include_rejected` действуют только когда `status` не
    задан: без них архивные и отклонённые замечания в выдачу не попадают (см.
    `_remark_filters`)."""
    where, params = _remark_filters(doc_id, page_num, kind, status, author_id, q,
                                        tag, category, category_source, section_id,
                                        in_pool, include_archived, include_rejected)
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT a.*, u.display_name AS author_name
            FROM remarks a
            LEFT JOIN users u ON u.id = a.author_id
            {where}
            ORDER BY a.updated_at DESC, a.rowid_pk DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
        result = []
        for row in rows:
            item = _remark_row_to_dict(row)
            item["authorName"] = row["author_name"]
            # authorEmail не отдаётся: email в системе больше нет
            # (docs/anonymity-model.md).
            result.append(item)
        _attach_tags(conn, result)
        if with_pool:
            survey.attach_pool(conn, result)
        return result


def count_remarks(
    doc_id: Optional[str] = None,
    page_num: Optional[str] = None,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    author_id: Optional[int] = None,
    q: Optional[str] = None,
    tag: Optional[str] = None,
    category: Optional[str] = None,
    category_source: Optional[str] = None,
    section_id: Optional[str] = None,
    in_pool: Optional[bool] = None,
    include_archived: bool = False,
    include_rejected: bool = False,
) -> int:
    where, params = _remark_filters(doc_id, page_num, kind, status, author_id, q,
                                        tag, category, category_source, section_id,
                                        in_pool, include_archived, include_rejected)
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM remarks a {where}", params
        ).fetchone()
    return row["n"]


def get_stats() -> Dict[str, Any]:
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            """
            SELECT doc_id, status, COUNT(*) AS n
            FROM remarks
            GROUP BY doc_id, status
            """
        ).fetchall()
        recent_rows = conn.execute(
            """
            SELECT h.doc_id, h.page_num, h.remark_id, h.action, h.created_at, u.display_name AS author_name
            FROM remark_history h
            LEFT JOIN users u ON u.id = h.author_id
            ORDER BY h.id DESC
            LIMIT 10
            """
        ).fetchall()

    docs: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        doc = docs.setdefault(
            row["doc_id"], {"docId": row["doc_id"], "published": 0, "draft": 0,
                            "rejected": 0, "archived": 0}
        )
        if row["status"] in doc:
            doc[row["status"]] = row["n"]

    recent_activity = [
        {
            "docId": row["doc_id"],
            "pageNum": row["page_num"],
            "remarkId": row["remark_id"],
            "action": row["action"],
            "authorName": row["author_name"],
            "createdAt": row["created_at"],
        }
        for row in recent_rows
    ]

    return {
        "docs": sorted(docs.values(), key=lambda d: d["docId"]),
        "recentActivity": recent_activity,
    }
