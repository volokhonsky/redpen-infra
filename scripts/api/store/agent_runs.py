"""Прогоны агентов."""

import json
import sqlite3
from typing import Any, Dict, List, Optional

from store import connection, revisions


# ===== Agent runs (прогоны агентов) =====
#
# ВНИМАНИЕ: подсистема НЕ подключена к API. Ни один эндпоинт в main.py не
# вызывает start_agent_run/finish_agent_run, поэтому agent_runs на проде пуста,
# а agent_run_id во всех мутациях остаётся None. Живыми её держат только тесты
# (tests/test_agent_runs.py). Это заготовка под §3 «Агенты как участники с
# авторством» плана docs/editor-app-plan-2026-08.md; удалять до его исполнения
# не нужно, но и считать работающей — тоже.


def _agent_run_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "actorId": row["actor_id"],
        "agentName": row["agent_name"],
        "agentVersion": row["agent_version"],
        "model": row["model"],
        "promptPath": row["prompt_path"],
        "promptSha256": row["prompt_sha256"],
        "docId": row["doc_id"],
        "sectionId": row["section_id"],
        "status": row["status"],
        "notes": row["notes"],
        "startedAt": row["started_at"],
        "finishedAt": row["finished_at"],
    }


def start_agent_run(
    actor_id: int,
    agent_name: str,
    agent_version: str,
    model: Optional[str] = None,
    prompt_path: Optional[str] = None,
    prompt_sha256: Optional[str] = None,
    params_json: Optional[str] = None,
    doc_id: Optional[str] = None,
    section_id: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Открыть прогон. Его id проставляется каждой ревизии этого прогона."""
    conn = connection.get_connection()
    with connection.lock:
        cur = conn.execute(
            """
            INSERT INTO agent_runs
              (actor_id, agent_name, agent_version, model, prompt_path, prompt_sha256,
               params_json, doc_id, section_id, status, notes, started_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
            """,
            (actor_id, agent_name, agent_version, model, prompt_path, prompt_sha256,
             params_json, doc_id, section_id, notes, connection.now_iso()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _agent_run_row_to_dict(row)


def finish_agent_run(run_id: int, status: str = "done",
                     notes: Optional[str] = None) -> Optional[Dict[str, Any]]:
    conn = connection.get_connection()
    with connection.lock:
        conn.execute(
            "UPDATE agent_runs SET status = ?, finished_at = ?, "
            "notes = COALESCE(?, notes) WHERE id = ?",
            (status, connection.now_iso(), notes, run_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
    return _agent_run_row_to_dict(row) if row else None


def list_agent_runs(actor_id: Optional[int] = None, doc_id: Optional[str] = None,
                    limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if actor_id is not None:
        clauses.append("r.actor_id = ?")
        params.append(actor_id)
    if doc_id is not None:
        clauses.append("r.doc_id = ?")
        params.append(doc_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT r.*, (SELECT COUNT(*) FROM remark_history h
                          WHERE h.agent_run_id = r.id) AS n_revisions
            FROM agent_runs r {where}
            ORDER BY r.id DESC LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    result = []
    for row in rows:
        item = _agent_run_row_to_dict(row)
        item["revisionCount"] = row["n_revisions"]
        result.append(item)
    return result


def list_run_revisions(run_id: int) -> List[Dict[str, Any]]:
    """Ревизии одного прогона, старые первыми — что именно он натворил."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            "SELECT doc_id, page_num, remark_id, id, rev_no, action, summary "
            "FROM remark_history WHERE agent_run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
    return [
        {"id": r["id"], "docId": r["doc_id"], "pageNum": r["page_num"],
         "remarkId": r["remark_id"], "revNo": r["rev_no"], "action": r["action"],
         "summary": r["summary"]}
        for r in rows
    ]


def plan_agent_run_revert(run_id: int) -> List[Dict[str, Any]]:
    """Что нужно сделать, чтобы отменить прогон целиком.

    Для каждого затронутого замечания ищем ревизию, предшествующую первой ревизии
    этого прогона, и возвращаем её как целевое состояние. Если такой ревизии нет,
    замечание создал сам прогон — его нужно удалить (мягко: ничего не стирается).

    Возвращается план, а не результат: откат прогона — операция на сотни строк,
    и человек должен увидеть её объём до, а не после."""
    conn = connection.get_connection()
    with connection.lock:
        touched = conn.execute(
            "SELECT doc_id, page_num, remark_id, MIN(id) AS first_id "
            "FROM remark_history WHERE agent_run_id = ? "
            "GROUP BY doc_id, page_num, remark_id ORDER BY doc_id, page_num, remark_id",
            (run_id,),
        ).fetchall()
        plan: List[Dict[str, Any]] = []
        for row in touched:
            before = conn.execute(
                """
                SELECT id, rev_no, snapshot FROM remark_history
                WHERE doc_id = ? AND page_num = ? AND remark_id = ? AND id < ?
                ORDER BY id DESC LIMIT 1
                """,
                (row["doc_id"], row["page_num"], row["remark_id"], row["first_id"]),
            ).fetchone()
            item = {
                "docId": row["doc_id"],
                "pageNum": row["page_num"],
                "remarkId": row["remark_id"],
            }
            if before is None:
                item["action"] = "delete"
                item["targetRevId"] = None
                item["targetRevNo"] = None
            else:
                item["action"] = "restore"
                item["targetRevId"] = before["id"]
                item["targetRevNo"] = before["rev_no"]
                try:
                    item["snapshot"] = revisions.normalize_snapshot(json.loads(before["snapshot"]))
                except (TypeError, ValueError):
                    item["snapshot"] = None
            plan.append(item)
    return plan
