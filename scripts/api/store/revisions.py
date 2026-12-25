"""Журнал ревизий замечаний."""

import json
import sqlite3
from typing import Any, Dict, List, Optional

import remark_actions
import remark_kinds
from store import connection


class RevisionConflict(RuntimeError):
    """Замечание успели изменить после того, как клиент его прочитал."""

    def __init__(self, current: int) -> None:
        super().__init__(f"remark is at revision {current}")
        self.current = current


#: Значения вида замечания до переименования сущности (2026-08-29).
LEGACY_KINDS = remark_kinds.LEGACY_KINDS


def normalize_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Привести снапшот ревизии к текущим именам полей.

    Журнал ревизий — аудит, и переписывать его миграцией нельзя: это превратило
    бы запись о прошлом в реконструкцию. Поэтому старые снапшоты (ключи annId /
    annType, значения main / comment) нормализуются на чтении. Бессрочно:
    строки, записанные до переименования, останутся в базе навсегда.
    """
    if not isinstance(snapshot, dict):
        return snapshot
    out = dict(snapshot)
    if "remarkId" not in out and "annId" in out:
        out["remarkId"] = out["annId"]
    kind = out.get("kind") or out.get("annType")
    if kind is not None:
        # Упразднённый general показываем как обычное замечание: тип без якоря
        # на скане больше не существует, см. docs/general-migration-map.json.
        out["kind"] = LEGACY_KINDS.get(kind, "minor" if kind == "general" else kind)
    # Статус `deleted` упразднён в 2026-09 в пользу `archived`. Строки таблицы
    # перевела миграция, а снимок без этого вернул бы старое значение при откате.
    if out.get("status") == "deleted":
        out["status"] = "archived"
    return out


def insert_history(
    conn: sqlite3.Connection,
    doc_id: str,
    page_num: str,
    remark_id: str,
    action: str,
    snapshot: Dict[str, Any],
    author_id: Optional[int],
    summary: Optional[str] = None,
    agent_run_id: Optional[int] = None,
) -> None:
    """Записать ревизию. Вызывается внутри той же транзакции, что и правка.

    `rev_no` и `parent_rev_id` считаются здесь, а не триггером: нумерация ведётся
    в пределах одного замечания, а не всей таблицы, и должна быть непрерывной,
    чтобы «версия 3» в ссылке означала то же самое завтра.

    Состав изменения (`changes`) вычисляется здесь же диффом со снимком
    предыдущей ревизии: одно сохранение может менять несколько вещей сразу, а
    направление перехода статуса (публикация против возврата в черновики) видно
    только тому, кто знает оба состояния. Запрос за родителем всё равно нужен
    ради нумерации — снимок берётся из него же, лишнего обращения не возникает.
    """
    prev = conn.execute(
        """
        SELECT id, rev_no, snapshot FROM remark_history
        WHERE doc_id = ? AND page_num = ? AND remark_id = ?
        ORDER BY id DESC LIMIT 1
        """,
        (doc_id, page_num, remark_id),
    ).fetchone()
    prev_snapshot = None
    unreadable_parent = False
    if prev is not None:
        try:
            prev_snapshot = normalize_snapshot(json.loads(prev["snapshot"]))
        except (TypeError, ValueError):
            # Битый снимок в журнале не повод срывать правку, но и сравнивать с
            # пустотой нельзя: вышло бы «изменилось всё». Состав остаётся
            # невычисленным, как у ревизий до появления колонки.
            unreadable_parent = True
    if unreadable_parent:
        changes = None
    else:
        changes = remark_actions.with_provenance(
            action, remark_actions.diff_snapshots(prev_snapshot, snapshot)
        )
    conn.execute(
        """
        INSERT INTO remark_history
          (doc_id, page_num, remark_id, action, snapshot, author_id, created_at,
           rev_no, parent_rev_id, agent_run_id, summary, changes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (doc_id, page_num, remark_id, action, json.dumps(snapshot, ensure_ascii=False),
         author_id, connection.now_iso(),
         (prev["rev_no"] or 0) + 1 if prev else 1,
         prev["id"] if prev else None,
         agent_run_id, summary,
         json.dumps(changes, ensure_ascii=False) if changes is not None else None),
    )


def add_history(
    doc_id: str,
    page_num: str,
    remark_id: str,
    action: str,
    snapshot: Dict[str, Any],
    author_id: Optional[int] = None,
) -> None:
    conn = connection.get_connection()
    with connection.lock:
        insert_history(conn, doc_id, page_num, remark_id, action, snapshot, author_id)
        conn.commit()


def head_rev_no_in(conn: sqlite3.Connection, doc_id: str, page_num: str,
                 remark_id: str) -> int:
    """Номер последней ревизии замечания, 0 — ревизий нет. Вызывается под lock."""
    return conn.execute(
        "SELECT MAX(rev_no) AS m FROM remark_history "
        "WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
        (doc_id, page_num, remark_id),
    ).fetchone()["m"] or 0


def head_rev_no(doc_id: str, page_num: str, remark_id: str) -> int:
    """Номер последней ревизии: клиент возвращает его как `baseRevNo`."""
    conn = connection.get_connection()
    with connection.lock:
        return head_rev_no_in(conn, doc_id, page_num, remark_id)


def page_rev_nos(doc_id: str, page_num: str) -> Dict[str, int]:
    """Номера последних ревизий всех замечаний страницы: {remark_id: rev_no}."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            "SELECT remark_id, MAX(rev_no) AS m FROM remark_history "
            "WHERE doc_id = ? AND page_num = ? GROUP BY remark_id",
            (doc_id, page_num),
        ).fetchall()
    return {row["remark_id"]: row["m"] or 0 for row in rows}


def _history_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Одна сериализация ревизии на всех читателей.

    До этого `get_history_record` отдавала словарь уже, чем `list_history` (без
    `revNo`, `parentRevId`, `agentRunId`, `summary`), и одна и та же ревизия
    выглядела по-разному в зависимости от того, каким путём её запросили.
    """
    try:
        snapshot = normalize_snapshot(json.loads(row["snapshot"]))
    except (TypeError, ValueError):
        snapshot = None
    try:
        changes = json.loads(row["changes"]) if row["changes"] else None
    except (TypeError, ValueError):
        changes = None
    if changes is not None and not isinstance(changes, list):
        changes = None
    return {
        "id": row["id"],
        "docId": row["doc_id"],
        "pageNum": row["page_num"],
        "remarkId": row["remark_id"],
        "action": row["action"],
        "snapshot": snapshot,
        "authorId": row["author_id"],
        "authorName": row["author_name"],
        "createdAt": row["created_at"],
        "revNo": row["rev_no"],
        "parentRevId": row["parent_rev_id"],
        "agentRunId": row["agent_run_id"],
        "summary": row["summary"],
        "changes": changes,
        # Ярлык считается на сервере, чтобы не заводить JS-двойник словаря
        # действий (см. remark_actions).
        "actionLabel": remark_actions.label(changes),
    }


def list_history(
    doc_id: Optional[str] = None,
    page_num: Optional[str] = None,
    remark_id: Optional[str] = None,
    author_id: Optional[int] = None,
    action: Optional[str] = None,
    changed: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Ревизии, новые сверху.

    `action` фильтрует по происхождению записи (create/update/import/...),
    `changed` — по составу изменения (токен remark_actions.ACTIONS). Это разные
    вопросы: «кто это записал» и «что при этом изменилось».
    """
    clauses: List[str] = []
    params: List[Any] = []
    if doc_id is not None:
        clauses.append("h.doc_id = ?")
        params.append(doc_id)
    if page_num is not None:
        clauses.append("h.page_num = ?")
        params.append(page_num)
    if remark_id is not None:
        clauses.append("h.remark_id = ?")
        params.append(remark_id)
    if author_id is not None:
        clauses.append("h.author_id = ?")
        params.append(author_id)
    if action is not None:
        clauses.append("h.action = ?")
        params.append(action)
    if changed is not None:
        # json_each по колонке: точное сравнение с элементом массива, в отличие
        # от LIKE, который спутал бы 'text' с гипотетическим 'text-something'.
        clauses.append(
            "EXISTS (SELECT 1 FROM json_each(h.changes) WHERE json_each.value = ?)"
        )
        params.append(changed)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT h.*, u.display_name AS author_name
            FROM remark_history h
            LEFT JOIN users u ON u.id = h.author_id
            {where}
            ORDER BY h.id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    return [_history_row_to_dict(row) for row in rows]


def get_history_record(hist_id: int) -> Optional[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            """
            SELECT h.*, u.display_name AS author_name
            FROM remark_history h
            LEFT JOIN users u ON u.id = h.author_id
            WHERE h.id = ?
            """,
            (hist_id,),
        ).fetchone()
    if row is None:
        return None
    return _history_row_to_dict(row)
