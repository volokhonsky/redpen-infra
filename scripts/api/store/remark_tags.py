"""Теги замечаний и источник категории."""

import re
import sqlite3
from typing import Any, Dict, List, Optional

import annotation_categories
from store import connection


# ===== Annotation tags =====

# `status` stays the canonical draft/published/rejected/archived flag; the matching tags
# are *derived* at render time (publisher.render_page_static), never stored, so
# there is no second source of truth to drift. Storing them is therefore an
# error, wherever the write comes from -- the API, import_remarks.py or the
# backfill script -- hence the check lives here rather than in main.py.
#
# `deleted` stays reserved though the status is gone (2026-09, migrated to
# `archived`): un-reserving an old name only invites a tag that means nothing.
RESERVED_TAGS = frozenset({"draft", "published", "deleted", "archived", "rejected"})

# Префикс зеркального тега категории. Тег `cat:<slug>` появляется в
# опубликованном JSON сам (publisher._render_item) и целиком выводится из
# колонки category; принимать его от клиента нельзя — иначе поле и тег
# разъедутся и снова встанет вопрос, какой из них главный.
CATEGORY_TAG_PREFIX = annotation_categories.CAT_PREFIX

#: Откуда взялась категория. Отвечает на вопрос, которого не может ответить сама
#: колонка `category`: «Прочее» там значит одновременно и честное «не приём, а
#: пояснение» (13 % корпуса), и «никто этим не занимался». Приёмка держится ровно
#: на этом различии, а в опубликованный JSON источник не попадает — он служебный.
#:
#:   default       — никто не назначал, стоит дефолт колонки;
#:   tags-backfill — грубая догадка category_for_tags(), требует проверки;
#:   agent         — решение агента-классификатора, ждёт приёмки;
#:   human         — назначено человеком, принято.
CATEGORY_SOURCES = ("default", "tags-backfill", "agent", "human")
DEFAULT_CATEGORY_SOURCE = "default"
#: Источник по умолчанию, когда категорию передали явно, а источник — нет.
#: Явная категория без указания источника приходит из редактора, то есть от человека.
EXPLICIT_CATEGORY_SOURCE = "human"


def normalize_category_source(raw: Any) -> str:
    if raw is None:
        return EXPLICIT_CATEGORY_SOURCE
    if raw not in CATEGORY_SOURCES:
        known = ", ".join(CATEGORY_SOURCES)
        raise ValueError(f"unknown category source {raw!r}; allowed: {known}")
    return raw

MAX_TAG_LENGTH = 64
MAX_TAGS_PER_ANNOTATION = 32

# Lowercase latin/digits, plus "-" inside a word and ":" as the prefix separator
# of the `prefix:value` convention (confidence:high, room for tc: later).
_TAG_RE = re.compile(r"^[a-z0-9]+([-:][a-z0-9]+)*$")


class TagError(ValueError):
    """Raised for a tag that is malformed or reserved."""


def normalize_tag(raw: Any) -> str:
    """Trim + lowercase a tag and validate it. Raises TagError."""
    if not isinstance(raw, str):
        raise TagError("tag must be a string")
    tag = raw.strip().lower()
    if not tag:
        raise TagError("tag must not be empty")
    if len(tag) > MAX_TAG_LENGTH:
        raise TagError(f"tag too long (max {MAX_TAG_LENGTH}): {tag[:MAX_TAG_LENGTH]}...")
    if tag in RESERVED_TAGS:
        raise TagError(f"tag '{tag}' is reserved (mirrors the status column, not stored)")
    if tag.startswith(CATEGORY_TAG_PREFIX):
        raise TagError(
            f"tag '{tag}' is reserved: the category is a field of its own, "
            f"set it via \"category\" instead"
        )
    if not _TAG_RE.match(tag):
        raise TagError(f"tag '{tag}' has invalid characters (allowed: a-z 0-9 - :)")
    return tag


def normalize_tags(raw: Any) -> List[str]:
    """Normalize an iterable of tags, dropping duplicates and keeping order."""
    if raw is None:
        raise TagError("tags must be a list")
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise TagError("tags must be a list")
    if len(raw) > MAX_TAGS_PER_ANNOTATION:
        raise TagError(f"too many tags (max {MAX_TAGS_PER_ANNOTATION})")
    seen: List[str] = []
    for item in raw:
        tag = normalize_tag(item)
        if tag not in seen:
            seen.append(tag)
    return seen


def set_tags(conn: sqlite3.Connection, remark_pk: int, tags: List[str]) -> None:
    """Replace the tag set of one remark. Caller holds lock and commits."""
    conn.execute("DELETE FROM remark_tags WHERE remark_pk = ?", (remark_pk,))
    if tags:
        conn.executemany(
            "INSERT INTO remark_tags (remark_pk, tag) VALUES (?, ?)",
            [(remark_pk, tag) for tag in tags],
        )


def read_tags(conn: sqlite3.Connection, remark_pk: int) -> List[str]:
    rows = conn.execute(
        "SELECT tag FROM remark_tags WHERE remark_pk = ? ORDER BY tag", (remark_pk,)
    ).fetchall()
    return [row["tag"] for row in rows]


def read_tags_batch(conn: sqlite3.Connection, pks: List[int]) -> Dict[int, List[str]]:
    """Tags for many remarks in one query -- the page renderer would
    otherwise do one SELECT per remark."""
    if not pks:
        return {}
    placeholders = ",".join("?" for _ in pks)
    rows = conn.execute(
        f"SELECT remark_pk, tag FROM remark_tags "
        f"WHERE remark_pk IN ({placeholders}) ORDER BY remark_pk, tag",
        pks,
    ).fetchall()
    out: Dict[int, List[str]] = {}
    for row in rows:
        out.setdefault(row["remark_pk"], []).append(row["tag"])
    return out


def list_all_tags(doc_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """[{tag, count}] over live remarks (not archived, not rejected), most used first."""
    conn = connection.get_connection()
    params: List[Any] = []
    where = "a.status NOT IN ('archived', 'rejected')"
    if doc_id is not None:
        where += " AND a.doc_id = ?"
        params.append(doc_id)
    with connection.lock:
        rows = conn.execute(
            f"""
            SELECT t.tag AS tag, COUNT(*) AS n
            FROM remark_tags t
            JOIN remarks a ON a.rowid_pk = t.remark_pk
            WHERE {where}
            GROUP BY t.tag
            ORDER BY n DESC, t.tag
            """,
            params,
        ).fetchall()
    return [{"tag": row["tag"], "count": row["n"]} for row in rows]
