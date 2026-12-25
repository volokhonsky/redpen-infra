"""Опрос: пул, респонденты, заходы, ответы."""

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import rating_scales
from store import connection


def _pool_state_batch(conn: sqlite3.Connection,
                      keys: List[Tuple[str, str, str]]) -> Dict[Tuple[str, str, str], int]:
    """Членство в пуле опроса и число полученных ответов — одним запросом на
    всю выдачу, а не по запросу на замечание.

    Ключ составной, поэтому склеиваем его через `\n`: перевод строки не может
    попасть ни в docId, ни в ключ страницы, ни в id замечания (все три
    проверяются регекспами на входе API). Индекс при этом не работает, но пул —
    сотни строк по замыслу: это список вопросов для человека, а не таблица
    данных.
    """
    if not keys:
        return {}
    joined = ["\n".join(k) for k in keys]
    placeholders = ",".join("?" for _ in joined)
    rows = conn.execute(
        f"""
        SELECT p.doc_id, p.page_num, p.remark_id,
               (SELECT COUNT(DISTINCT s.respondent_id) FROM survey_answers s
                 WHERE s.doc_id = p.doc_id AND s.page_num = p.page_num
                   AND s.remark_id = p.remark_id) AS answers
        FROM rating_pool p
        WHERE p.doc_id || char(10) || p.page_num || char(10) || p.remark_id
              IN ({placeholders})
        """,
        joined,
    ).fetchall()
    return {(r["doc_id"], r["page_num"], r["remark_id"]): r["answers"] for r in rows}


def attach_pool(conn: sqlite3.Connection, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Проставить `inPool`/`poolAnswers` каждому замечанию. Caller holds lock.

    Вызывается только из редакторских чтений и никогда — из тех, что питают
    публикацию: пул не является свойством замечания для читателя и в статику
    попадать не должен (`rating_pool` для того и заведена отдельной таблицей,
    а не тегом).
    """
    state = _pool_state_batch(
        conn, [(i["docId"], i["pageNum"], i["remarkId"]) for i in items]
    )
    for item in items:
        key = (item["docId"], item["pageNum"], item["remarkId"])
        item["inPool"] = key in state
        item["poolAnswers"] = state.get(key, 0)
    return items


# ===== ОПРОС: ПУЛ, РЕСПОНДЕНТЫ, ОТВЕТЫ =====
#
# Опрос спрашивает у людей вне закрытого круга то, на что круг ответить не
# может: интересен ли факт и можно ли предъявлять замечание в такой
# формулировке. Всё, что здесь есть, — рабочие данные: в статику не попадает
# ничего, ревизиями ответы не становятся (как и оценки участников).

#: Подпись респондента. Приписывается на чтении, в базе не хранится — потому
#: и не подделывается вводом псевдонима (docs/anonymity-model.md).
SURVEY_AUTHOR_PREFIX = "anonymous:"

#: Псевдоним — подпись, а не имя. Верхняя граница не техническая: длинная
#: строка на этом месте почти всегда означает, что человек вписал туда что-то
#: лишнее.
MIN_PSEUDONYM_LENGTH = 2
MAX_PSEUDONYM_LENGTH = 32

#: Сколько замечаний выдаётся за один заход опроса.
SURVEY_BATCH_SIZE = 10
MAX_SURVEY_BATCH_SIZE = 50


class SurveyError(ValueError):
    """Негодный псевдоним или неизвестный респондент."""


def survey_author(pseudonym: str) -> str:
    return SURVEY_AUTHOR_PREFIX + pseudonym


def normalize_pseudonym(raw: Any) -> str:
    """Псевдоним респондента.

    Двоеточие запрещено намеренно: подпись строится как `anonymous:<псевдоним>`,
    и без запрета человек мог бы представиться `anonymous:Пётр` и получить
    подпись, неотличимую от чужой. Управляющие символы убираются по той же
    причине — подпись должна выглядеть в списке так же, как её ввели.
    """
    name = " ".join(str(raw or "").split())
    if ":" in name:
        raise SurveyError("pseudonym must not contain ':'")
    if any(ch < " " or ch == "\x7f" for ch in name):
        raise SurveyError("pseudonym must not contain control characters")
    if not MIN_PSEUDONYM_LENGTH <= len(name) <= MAX_PSEUDONYM_LENGTH:
        raise SurveyError(
            f"pseudonym must be {MIN_PSEUDONYM_LENGTH}..{MAX_PSEUDONYM_LENGTH} characters"
        )
    return name


# --- пул ------------------------------------------------------------------


def _pool_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    item = {
        "docId": row["doc_id"],
        "pageNum": row["page_num"],
        "remarkId": row["remark_id"],
        "addedAt": row["added_at"],
        "addedBy": row["added_by"],
    }
    for extra, key in (("text", "text"), ("status", "status"), ("kind", "kind"),
                       ("answers", "answers")):
        if extra in row.keys():
            item[key] = row[extra]
    return item


def pool_add(doc_id: str, page_num: str, remark_id: str,
             added_by: Optional[int] = None) -> Dict[str, Any]:
    """Внести замечание в пул. Повтор — не ошибка: «уже там» и «положили» для
    вызывающего одно и то же."""
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        conn.execute(
            "INSERT OR IGNORE INTO rating_pool (doc_id, page_num, remark_id, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, page_num, remark_id, added_by, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM rating_pool WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
    return _pool_row_to_dict(row)


def pool_remove(doc_id: str, page_num: str, remark_id: str) -> bool:
    """Убрать из пула. False — его там и не было.

    Уже поставленные ответы не трогаются: убрать вопрос из раздачи и стереть
    полученные ответы — разные действия.
    """
    conn = connection.get_connection()
    with connection.lock:
        cur = conn.execute(
            "DELETE FROM rating_pool WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        )
        conn.commit()
    return cur.rowcount > 0


def pool_contains(doc_id: str, page_num: str, remark_id: str) -> bool:
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute(
            "SELECT 1 FROM rating_pool WHERE doc_id = ? AND page_num = ? AND remark_id = ?",
            (doc_id, page_num, remark_id),
        ).fetchone()
    return row is not None


def pool_list(doc_id: Optional[str] = None, limit: int = 200,
              offset: int = 0) -> Dict[str, Any]:
    """Пул с текстом замечания и числом полученных ответов — это список
    вопросов, и по одним идентификаторам он нечитаем."""
    conn = connection.get_connection()
    where = "WHERE p.doc_id = ?" if doc_id else ""
    params: List[Any] = [doc_id] if doc_id else []
    with connection.lock:
        total = conn.execute(
            f"SELECT COUNT(*) FROM rating_pool p {where}", tuple(params)
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT p.*, a.text AS text, a.status AS status, a.kind AS kind,
                   (SELECT COUNT(DISTINCT s.respondent_id) FROM survey_answers s
                     WHERE s.doc_id = p.doc_id AND s.page_num = p.page_num
                       AND s.remark_id = p.remark_id) AS answers
            FROM rating_pool p
            LEFT JOIN remarks a
              ON a.doc_id = p.doc_id AND a.page_num = p.page_num
             AND a.remark_id = p.remark_id
            {where}
            ORDER BY p.doc_id, p.page_num, p.remark_id
            LIMIT ? OFFSET ?
            """,
            tuple(params) + (limit, offset),
        ).fetchall()
    return {
        "items": [_pool_row_to_dict(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def pool_pick(respondent_id: int, limit: int = SURVEY_BATCH_SIZE) -> Dict[str, Any]:
    """Случайные замечания из пула, которых этот псевдоним ещё не оценивал.

    Считается по псевдониму, а не по заходу: вернувшемуся человеку раздавать
    заново то, что он уже оценил, незачем (см. start_survey_session).

    Случайность берётся у SQLite (`ORDER BY RANDOM()`): пул — сотни строк, а не
    миллионы, и выбирать иначе значило бы вычитывать его целиком ради десяти
    элементов. Выдаются только идентификаторы: текст замечания опросник берёт
    с обычной читательской страницы (`?only=`), и второго пути к тексту
    заводить не нужно.

    Раздаются только живые замечания (опубликованные и черновики). Отклонённое
    или убранное в архив из пула не вычёркивается — снимет решение, и оно
    снова пойдёт в раздачу, — но спрашивать о нём людей незачем. Ответы,
    данные раньше, остаются и в ленте, и в сводке.
    """
    conn = connection.get_connection()
    with connection.lock:
        remaining = conn.execute(
            """
            SELECT COUNT(*) FROM rating_pool p
            WHERE EXISTS (
              SELECT 1 FROM remarks a
              WHERE a.doc_id = p.doc_id AND a.page_num = p.page_num
                AND a.remark_id = p.remark_id
                AND a.status IN ('published', 'draft')
            ) AND NOT EXISTS (
              SELECT 1 FROM survey_answers s
              WHERE s.respondent_id = ? AND s.doc_id = p.doc_id
                AND s.page_num = p.page_num AND s.remark_id = p.remark_id
            )
            """,
            (respondent_id,),
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT p.doc_id, p.page_num, p.remark_id FROM rating_pool p
            WHERE EXISTS (
              SELECT 1 FROM remarks a
              WHERE a.doc_id = p.doc_id AND a.page_num = p.page_num
                AND a.remark_id = p.remark_id
                AND a.status IN ('published', 'draft')
            ) AND NOT EXISTS (
              SELECT 1 FROM survey_answers s
              WHERE s.respondent_id = ? AND s.doc_id = p.doc_id
                AND s.page_num = p.page_num AND s.remark_id = p.remark_id
            )
            ORDER BY RANDOM()
            LIMIT ?
            """,
            (respondent_id, limit),
        ).fetchall()
    return {
        "items": [{"docId": r["doc_id"], "pageNum": r["page_num"],
                   "remarkId": r["remark_id"]} for r in rows],
        "remaining": remaining,
    }


# --- респонденты ----------------------------------------------------------


def _hash_survey_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def start_survey_session(pseudonym: str) -> Dict[str, Any]:
    """Начать заход: назваться псевдонимом и получить токен сессии.

    Совпадение псевдонимов теперь значимо: одно имя — один респондент, и
    вернувшийся под ним человек продолжает свой опрос, а не начинает заново
    (до 2026-09-01 каждый заход заводил своего респондента, и уже оценённое
    раздавали повторно). Цена решения названа в docs/anonymity-model.md: имя
    без секрета, и назваться чужим псевдонимом может кто угодно.

    Возвращает и `returning` — были ли у этого имени заходы раньше: опроснику
    этого хватает, чтобы сказать «продолжаем», а не «начинаем».
    """
    name = normalize_pseudonym(pseudonym)
    token = secrets.token_hex(32)
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        row = conn.execute(
            "SELECT id FROM survey_respondents WHERE pseudonym = ?", (name,)
        ).fetchone()
        if row is None:
            respondent_id = conn.execute(
                "INSERT INTO survey_respondents (pseudonym, created_at, last_seen_at) "
                "VALUES (?, ?, ?)",
                (name, now, now),
            ).lastrowid
            returning = False
        else:
            respondent_id = row["id"]
            conn.execute("UPDATE survey_respondents SET last_seen_at = ? WHERE id = ?",
                         (now, respondent_id))
            returning = True
        session_id = conn.execute(
            "INSERT INTO survey_sessions (respondent_id, token_hash, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?)",
            (respondent_id, _hash_survey_token(token), now, now),
        ).lastrowid
        conn.commit()
    return {
        "respondentId": respondent_id,
        "sessionId": session_id,
        "pseudonym": name,
        "author": survey_author(name),
        "token": token,
        "createdAt": now,
        "returning": returning,
    }


#: Насколько часто пересчитывается отметка «ещё отвечает». Отметка нужна
#: админу, чтобы отличить брошенный заход от живого, и минутной точности для
#: этого более чем достаточно.
LAST_SEEN_GRANULARITY_SEC = 60


def _last_seen_is_fresh(stored: Optional[str], now: datetime) -> bool:
    """Стоит ли оставить записанную отметку как есть."""
    if not stored:
        return False
    try:
        was = datetime.fromisoformat(stored)
    except ValueError:
        return False
    return 0 <= (now - was).total_seconds() < LAST_SEEN_GRANULARITY_SEC


def get_session_by_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    """Сессия по токену вместе с её псевдонимом.

    Отметка last_seen_at обновляется здесь же — и у сессии, и у респондента:
    другого места, где видно, что человек ещё отвечает, нет. Но не на каждом
    запросе: до 2026-09-05 любое чтение опроса стоило двух UPDATE и commit,
    то есть записи на диск, — а через эту функцию проходит каждый запрос
    опроса, включая раздачу очередной порции. Теперь запись идёт не чаще раза
    в LAST_SEEN_GRANULARITY_SEC."""
    if not token:
        return None
    conn = connection.get_connection()
    now = datetime.utcnow()
    with connection.lock:
        row = conn.execute(
            """
            SELECT s.id AS session_id, s.respondent_id, s.created_at,
                   s.last_seen_at AS session_seen,
                   r.pseudonym AS pseudonym, r.last_seen_at AS respondent_seen
            FROM survey_sessions s
            JOIN survey_respondents r ON r.id = s.respondent_id
            WHERE s.token_hash = ?
            """,
            (_hash_survey_token(token),),
        ).fetchone()
        if row is None:
            return None
        stamp = now.isoformat()
        wrote = False
        if not _last_seen_is_fresh(row["session_seen"], now):
            conn.execute("UPDATE survey_sessions SET last_seen_at = ? WHERE id = ?",
                         (stamp, row["session_id"]))
            wrote = True
        if not _last_seen_is_fresh(row["respondent_seen"], now):
            conn.execute("UPDATE survey_respondents SET last_seen_at = ? WHERE id = ?",
                         (stamp, row["respondent_id"]))
            wrote = True
        if wrote:
            conn.commit()
    return {
        "sessionId": row["session_id"],
        "respondentId": row["respondent_id"],
        "pseudonym": row["pseudonym"],
        "author": survey_author(row["pseudonym"]),
        "createdAt": row["created_at"],
    }


def list_respondents(limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    """Псевдонимы со счётчиками — админский список «кто отвечал».

    Токен не отдаётся: его в базе и нет, только хеш.
    """
    conn = connection.get_connection()
    with connection.lock:
        total = conn.execute("SELECT COUNT(*) FROM survey_respondents").fetchone()[0]
        rows = conn.execute(
            """
            SELECT r.id, r.pseudonym, r.created_at, r.last_seen_at,
                   (SELECT COUNT(*) FROM survey_sessions x WHERE x.respondent_id = r.id)
                     AS sessions,
                   (SELECT COUNT(*) FROM survey_answers y WHERE y.respondent_id = r.id)
                     AS answers,
                   (SELECT COUNT(DISTINCT y.doc_id || '/' || y.page_num || '/' || y.remark_id)
                      FROM survey_answers y WHERE y.respondent_id = r.id) AS remarks
            FROM survey_respondents r
            ORDER BY COALESCE(r.last_seen_at, r.created_at) DESC, r.id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return {
        "items": [
            {
                "id": row["id"],
                "pseudonym": row["pseudonym"],
                "author": survey_author(row["pseudonym"]),
                "createdAt": row["created_at"],
                "lastSeenAt": row["last_seen_at"],
                "sessions": row["sessions"],
                "answers": row["answers"],
                "remarks": row["remarks"],
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def list_survey_sessions(respondent_id: int) -> List[Dict[str, Any]]:
    """Заходы одного псевдонима, свежие сверху."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            """
            SELECT s.id, s.created_at, s.last_seen_at,
                   (SELECT COUNT(*) FROM survey_answers y WHERE y.session_id = s.id)
                     AS answers,
                   (SELECT COUNT(DISTINCT y.doc_id || '/' || y.page_num || '/' || y.remark_id)
                      FROM survey_answers y WHERE y.session_id = s.id) AS remarks
            FROM survey_sessions s
            WHERE s.respondent_id = ?
            ORDER BY s.id DESC
            """,
            (respondent_id,),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "createdAt": row["created_at"],
            "lastSeenAt": row["last_seen_at"],
            "answers": row["answers"],
            "remarks": row["remarks"],
        }
        for row in rows
    ]


def delete_survey_session(session_id: int) -> Optional[Dict[str, Any]]:
    """Стереть один заход опроса вместе с его ответами. Необратимо.

    Имя с суффиксом `survey_`, потому что `delete_session` в этом модуле уже
    занято сессией участника круга — это разные субъекты и разные таблицы.

    Псевдоним остаётся: у него могли быть и другие заходы, а пустой респондент
    — это просто имя, под которым больше ничего не сказано.

    Связанные строки вычищаются явно: `PRAGMA foreign_keys` на рабочем
    соединении не включён (см. get_connection), каскада не будет. Ревизией
    это не является — ответы опроса ревизиями замечания не были и не станут.
    """
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute("SELECT respondent_id FROM survey_sessions WHERE id = ?",
                           (session_id,)).fetchone()
        if row is None:
            return None
        answers = conn.execute("DELETE FROM survey_answers WHERE session_id = ?",
                               (session_id,)).rowcount
        conn.execute("DELETE FROM survey_sessions WHERE id = ?", (session_id,))
        conn.commit()
    return {"answers": answers, "sessions": 1, "respondentId": row["respondent_id"]}


def delete_respondent(respondent_id: int) -> Optional[Dict[str, Any]]:
    """Стереть псевдоним целиком: все его заходы и все ответы. Необратимо."""
    conn = connection.get_connection()
    with connection.lock:
        row = conn.execute("SELECT pseudonym FROM survey_respondents WHERE id = ?",
                           (respondent_id,)).fetchone()
        if row is None:
            return None
        answers = conn.execute("DELETE FROM survey_answers WHERE respondent_id = ?",
                               (respondent_id,)).rowcount
        sessions = conn.execute("DELETE FROM survey_sessions WHERE respondent_id = ?",
                                (respondent_id,)).rowcount
        conn.execute("DELETE FROM survey_respondents WHERE id = ?", (respondent_id,))
        conn.commit()
    return {"answers": answers, "sessions": sessions, "pseudonym": row["pseudonym"]}


def prune_empty_survey_sessions(older_than_days: int,
                                apply: bool = False) -> Dict[str, int]:
    """Убрать заходы опроса, не оставившие ни одного ответа.

    Завести заход может кто угодно: `POST /api/survey/session` — единственный
    путь в системе, где посторонний человек создаёт строки. Срока жизни у этих
    строк не было, уборки тоже, так что таблицы росли ровно столько, сколько
    кто-нибудь стучится в опрос.

    Убираются только заходы без ответов и старше указанного срока, а вместе с
    ними — псевдонимы, у которых после этого не осталось ни заходов, ни
    ответов. Псевдоним, сказавший хоть слово, не трогается никогда: это данные
    опроса, а не мусор.

    Без `apply` только считает.
    """
    cutoff = (datetime.utcnow() - timedelta(days=older_than_days)).isoformat()
    conn = connection.get_connection()
    with connection.lock:
        sessions = [row["id"] for row in conn.execute(
            """
            SELECT s.id FROM survey_sessions s
            WHERE s.created_at < ?
              AND NOT EXISTS (SELECT 1 FROM survey_answers a
                              WHERE a.session_id = s.id)
            """,
            (cutoff,),
        ).fetchall()]
        respondents = [row["id"] for row in conn.execute(
            """
            SELECT r.id FROM survey_respondents r
            WHERE NOT EXISTS (SELECT 1 FROM survey_answers a
                              WHERE a.respondent_id = r.id)
              AND NOT EXISTS (SELECT 1 FROM survey_sessions s
                              WHERE s.respondent_id = r.id
                                AND s.id NOT IN (%s))
            """ % ",".join("?" * len(sessions) or ["-1"]),
            # `-1` вместо пустого списка: `s.id NOT IN (NULL)` в SQL даёт NULL,
            # а не «истину», и пустой список молча превратил бы условие в
            # «сессий нет ни у кого».
            tuple(sessions),
        ).fetchall()]
        if apply and sessions:
            conn.executemany("DELETE FROM survey_sessions WHERE id = ?",
                             [(sid,) for sid in sessions])
        if apply and respondents:
            conn.executemany("DELETE FROM survey_respondents WHERE id = ?",
                             [(rid,) for rid in respondents])
        if apply and (sessions or respondents):
            conn.commit()
    return {"sessions": len(sessions), "respondents": len(respondents)}


# --- ответы ---------------------------------------------------------------


def set_survey_answer(respondent_id: int, session_id: int, doc_id: str, page_num: str,
                      remark_id: str, question: str, value: Optional[int] = None,
                      text: Optional[str] = None) -> None:
    """Ответ на один вопрос: либо число (шкала), либо текст (открытый вопрос).
    Значения нормализует вызывающий (rating_scales), сюда приходят уже
    проверенные.

    Ключ посессионный: повтор внутри одного захода перезаписывает — человек
    передумал, и это исправление, а не второй голос. Другой заход того же
    псевдонима оставит отдельную строку; в сводке (survey_results) числовой
    голос всё равно сведётся к одному, а тексты показываются все.
    """
    if (value is None) == (text is None):
        raise ValueError("survey answer must carry exactly one of value/text")
    conn = connection.get_connection()
    now = connection.now_iso()
    with connection.lock:
        conn.execute(
            """
            INSERT INTO survey_answers
              (respondent_id, session_id, doc_id, page_num, remark_id, question,
               value, text, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id, doc_id, page_num, remark_id, question) DO UPDATE SET
              value = excluded.value,
              text = excluded.text,
              updated_at = excluded.updated_at
            """,
            (respondent_id, session_id, doc_id, page_num, remark_id, question,
             value, text, now, now),
        )
        conn.commit()


def delete_survey_answer(session_id: int, doc_id: str, page_num: str,
                         remark_id: str, question: str) -> None:
    """Стереть ответ на один вопрос. Нужно открытым вопросам: пустое поле
    означает «ответа нет», а строка без числа и без текста запрещена CHECK.
    По заходу, а не по псевдониму: чужой заход человек не переписывает."""
    conn = connection.get_connection()
    with connection.lock:
        conn.execute(
            "DELETE FROM survey_answers WHERE session_id = ? AND doc_id = ? "
            "AND page_num = ? AND remark_id = ? AND question = ?",
            (session_id, doc_id, page_num, remark_id, question),
        )
        conn.commit()


def list_survey_answers(doc_id: str, page_num: str, remark_id: str) -> List[Dict[str, Any]]:
    """Ответы по одному замечанию — для ленты (timeline). Подпись собирается
    на чтении, префикс в базе не лежит.

    Отдаются все строки, включая повторы одного псевдонима из разных заходов:
    лента показывает события, а не сводку. Сводит голоса survey_results.
    `value` и `text` взаимоисключающи — какой из них заполнен, решает вопрос."""
    conn = connection.get_connection()
    with connection.lock:
        rows = conn.execute(
            """
            SELECT s.*, r.pseudonym AS pseudonym
            FROM survey_answers s
            LEFT JOIN survey_respondents r ON r.id = s.respondent_id
            WHERE s.doc_id = ? AND s.page_num = ? AND s.remark_id = ?
            ORDER BY s.id
            """,
            (doc_id, page_num, remark_id),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "respondentId": row["respondent_id"],
            "sessionId": row["session_id"],
            "author": survey_author(row["pseudonym"]) if row["pseudonym"] else None,
            "question": row["question"],
            "value": row["value"],
            "text": row["text"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        for row in rows
    ]


def _survey_comments_batch(
    conn: sqlite3.Connection,
    keys: List[Tuple[str, str, str]],
) -> Dict[Tuple[str, str, str], List[Dict[str, Any]]]:
    """Тексты открытых ответов по адресам текущей страницы результатов — одним
    запросом (форма как у `_pool_state_batch`: составной ключ склеен через
    `\n`, который не проходит во входные регекспы docId/page/id).

    Отдаются все, а не последний по псевдониму: текст не усредняется, и второй
    ответ того же человека — не поправка к первому, а вторая мысль. Повтор при
    этом редок — pool_pick не раздаёт уже отвеченное."""
    if not keys:
        return {}
    open_questions = rating_scales.open_names()
    if not open_questions:
        return {}
    joined = ["\n".join(k) for k in keys]
    key_marks = ",".join("?" for _ in joined)
    question_marks = ",".join("?" for _ in open_questions)
    rows = conn.execute(
        f"""
        SELECT s.doc_id, s.page_num, s.remark_id, s.question, s.text, s.created_at,
               r.pseudonym AS pseudonym
        FROM survey_answers s
        LEFT JOIN survey_respondents r ON r.id = s.respondent_id
        WHERE s.question IN ({question_marks}) AND s.text IS NOT NULL
          AND s.doc_id || char(10) || s.page_num || char(10) || s.remark_id
              IN ({key_marks})
        ORDER BY s.id
        """,
        tuple(open_questions) + tuple(joined),
    ).fetchall()
    out: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(
            (row["doc_id"], row["page_num"], row["remark_id"]), []
        ).append({
            "author": survey_author(row["pseudonym"]) if row["pseudonym"] else None,
            "question": row["question"],
            "text": row["text"],
            "createdAt": row["created_at"],
        })
    return out


def survey_results(doc_id: Optional[str] = None, limit: int = 100,
                   offset: int = 0) -> Dict[str, Any]:
    """Сводка ответов по замечаниям — таблица результатов опроса.

    Считается по `survey_answers`, а не по пулу: замечание могли убрать из
    раздачи, но полученные ответы от этого никуда не делись и в отчёте остаются.
    Шкалы меры сводятся средним, «можно ли публиковать» — двумя счётчиками:
    среднее по вопросу «да или нет» ничего не сообщает.

    Числовой голос сводится к псевдониму, а не к строке: ключ в
    `survey_answers` посессионный, и один человек, дважды добравшийся до
    замечания из разных заходов, оставил две строки. В сводку идёт только
    последняя из них — иначе повтор двоил бы голос. Открытые ответы, наоборот,
    показываются все (`_survey_comments_batch`): текст не усредняется, и вторая
    мысль — не поправка к первой.
    """
    conn = connection.get_connection()
    where = "WHERE s.doc_id = ?" if doc_id else ""
    params: List[Any] = [doc_id] if doc_id else []
    with connection.lock:
        # Тот же отбор, что и у строк ниже (только числовые ответы) — иначе
        # замечание с одним лишь текстом попадало бы в счётчик, но не в
        # страницу, и постраничная выдача разъезжалась бы. Через API такое
        # замечание и не завести: текст без единой оценки отвергается (400).
        total = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM survey_answers s {where} "
            f"{'AND' if where else 'WHERE'} s.value IS NOT NULL "
            f"GROUP BY s.doc_id, s.page_num, s.remark_id)",
            tuple(params),
        ).fetchone()[0]
        # `answered` — только числовые ответы: открытые в средние не идут и
        # `raters` не поднимают (человек мог написать текст, не ответив ни по
        # одной шкале, — считать его «оценившим» было бы неверно).
        rows = conn.execute(
            f"""
            WITH answered AS (
              SELECT * FROM survey_answers WHERE value IS NOT NULL
            ), latest AS (
              SELECT * FROM answered s
              WHERE s.id = (
                SELECT s2.id FROM answered s2
                WHERE s2.respondent_id = s.respondent_id AND s2.doc_id = s.doc_id
                  AND s2.page_num = s.page_num AND s2.remark_id = s.remark_id
                  AND s2.question = s.question
                ORDER BY s2.updated_at DESC, s2.id DESC LIMIT 1
              )
            )
            SELECT s.doc_id, s.page_num, s.remark_id,
                   COUNT(DISTINCT s.respondent_id) AS raters,
                   SUM(CASE WHEN s.question = 'interest' THEN 1 ELSE 0 END) AS interest_n,
                   AVG(CASE WHEN s.question = 'interest' THEN s.value END) AS interest_avg,
                   SUM(CASE WHEN s.question = 'importance' THEN 1 ELSE 0 END) AS importance_n,
                   AVG(CASE WHEN s.question = 'importance' THEN s.value END) AS importance_avg,
                   SUM(CASE WHEN s.question = 'admissibility' AND s.value = 2 THEN 1 ELSE 0 END) AS yes_n,
                   SUM(CASE WHEN s.question = 'admissibility' AND s.value = 1 THEN 1 ELSE 0 END) AS no_n,
                   MAX(s.updated_at) AS updated_at,
                   a.text AS text, a.status AS status
            FROM latest s
            LEFT JOIN remarks a
              ON a.doc_id = s.doc_id AND a.page_num = s.page_num
             AND a.remark_id = s.remark_id
            {where}
            GROUP BY s.doc_id, s.page_num, s.remark_id
            ORDER BY s.doc_id, s.page_num, s.remark_id
            LIMIT ? OFFSET ?
            """,
            tuple(params) + (limit, offset),
        ).fetchall()
        comments = _survey_comments_batch(
            conn,
            [(row["doc_id"], row["page_num"], row["remark_id"]) for row in rows],
        )
    items = []
    for row in rows:
        items.append({
            "docId": row["doc_id"],
            "pageNum": row["page_num"],
            "remarkId": row["remark_id"],
            "text": row["text"],
            "status": row["status"],
            "raters": row["raters"],
            "updatedAt": row["updated_at"],
            "interest": {
                "count": row["interest_n"],
                "average": round(row["interest_avg"], 1) if row["interest_avg"] is not None else None,
            },
            "importance": {
                "count": row["importance_n"],
                "average": round(row["importance_avg"], 1) if row["importance_avg"] is not None else None,
            },
            "admissibility": {"yes": row["yes_n"], "no": row["no_n"]},
        })
        thread = comments.get((row["doc_id"], row["page_num"], row["remark_id"]), [])
        items[-1]["commentsN"] = len(thread)
        items[-1]["comments"] = thread
    return {"items": items, "total": total, "limit": limit, "offset": offset}
