"""Параграфы учебника."""

import sqlite3
from typing import Any, Dict, List, Optional

from store import connection


# ===== Sections (параграфы) =====


def replace_sections(doc_id: str, sections: List[Dict[str, Any]]) -> int:
    """Переписать список параграфов документа целиком.

    Целиком, а не по одному: manifest — источник правды, и параграф, исчезнувший
    из него, должен исчезнуть и здесь. Аннотации на параграфы не ссылаются
    (связь выводится по диапазону страниц), так что удалять безопасно."""
    conn = connection.get_connection()
    with connection.lock:
        conn.execute("DELETE FROM sections WHERE doc_id = ?", (doc_id,))
        conn.executemany(
            """
            INSERT INTO sections
              (doc_id, section_id, chapter_id, chapter_title, title,
               page_start, page_end, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (doc_id, str(s["sectionId"]), s.get("chapterId"), s.get("chapterTitle"),
                 s["title"], s.get("pageStart"), s.get("pageEnd"), i)
                for i, s in enumerate(sections)
            ],
        )
        conn.commit()
    return len(sections)


def _section_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "docId": row["doc_id"],
        "sectionId": row["section_id"],
        "chapterId": row["chapter_id"],
        "chapterTitle": row["chapter_title"],
        "title": row["title"],
        "pageStart": row["page_start"],
        "pageEnd": row["page_end"],
    }


#: Страница принадлежит параграфу, если её числовой ключ попадает в диапазон.
#: CAST по TEXT-ключу: '006' → 6, '000' → 0, '-01' → -1, то есть передний блок
#: (обложка, титул) ни в какой параграф не попадает — так и задумано.
PAGE_IN_SECTION = (
    "CAST(a.page_num AS INTEGER) BETWEEN s.page_start AND s.page_end"
)


def list_sections(doc_id: str) -> List[Dict[str, Any]]:
    """Параграфы документа со сводкой по замечаниям.

    Сводка — это доска работ: сколько всего, сколько опубликовано, сколько
    черновиков и сколько ещё не разобрано по категориям (category_source =
    'default'). Архивные в счёт не идут. Отклонённые не входят ни в «всего»,
    ни в «не разобрано» — решение по ним уже принято, — но считаются отдельной
    цифрой: сколько отсеяно, тоже часть доски работ."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT s.*,
              (SELECT COUNT(*) FROM remarks a
                WHERE a.doc_id = s.doc_id AND a.status NOT IN ('archived', 'rejected')
                  AND {PAGE_IN_SECTION}) AS n_total,
              (SELECT COUNT(*) FROM remarks a
                WHERE a.doc_id = s.doc_id AND a.status = 'published'
                  AND {PAGE_IN_SECTION}) AS n_published,
              (SELECT COUNT(*) FROM remarks a
                WHERE a.doc_id = s.doc_id AND a.status = 'draft'
                  AND {PAGE_IN_SECTION}) AS n_draft,
              (SELECT COUNT(*) FROM remarks a
                WHERE a.doc_id = s.doc_id AND a.status = 'rejected'
                  AND {PAGE_IN_SECTION}) AS n_rejected,
              (SELECT COUNT(*) FROM remarks a
                WHERE a.doc_id = s.doc_id AND a.status NOT IN ('archived', 'rejected')
                  AND a.category_source = 'default'
                  AND {PAGE_IN_SECTION}) AS n_unclassified,
              (SELECT MAX(a.updated_at) FROM remarks a
                WHERE a.doc_id = s.doc_id AND {PAGE_IN_SECTION}) AS last_activity
            FROM sections s
            WHERE s.doc_id = ?
            ORDER BY s.sort_order
            """,
            (doc_id,),
        ).fetchall()
    result = []
    for row in rows:
        item = _section_row_to_dict(row)
        item["counts"] = {
            "total": row["n_total"],
            "published": row["n_published"],
            "draft": row["n_draft"],
            "rejected": row["n_rejected"],
            "unclassified": row["n_unclassified"],
        }
        item["lastActivity"] = row["last_activity"]
        result.append(item)
    return result


def find_section_for_page(doc_id: str, page_num: str) -> Optional[Dict[str, Any]]:
    """Параграф, которому принадлежит страница, или None.

    None — законный ответ, а не ошибка: передний блок и аппарат главы
    (например стр. 269-277) не входят ни в один параграф."""
    try:
        page = int(page_num)
    except (TypeError, ValueError):
        return None
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            """
            SELECT * FROM sections
            WHERE doc_id = ? AND ? BETWEEN page_start AND page_end
            ORDER BY sort_order LIMIT 1
            """,
            (doc_id, page),
        ).fetchone()
    return _section_row_to_dict(row) if row else None
