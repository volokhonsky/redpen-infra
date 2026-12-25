"""Миграции базы, созданной прежними версиями.

Применённые записаны в таблице `schema_migrations` и второй раз не выполняются.
Новая миграция — функция от соединения и строка в конце AFTER_DDL. Имя строки
менять нельзя: по нему база помнит, что миграция уже была.

Каждая обязана переносить повторный запуск: базы, поднятые до появления журнала,
при первом старте проходят весь список заново, как раньше проходили при каждом."""

import logging
import sqlite3
from typing import Callable, Dict, List, Tuple

import remark_kinds
from store.connection import now_iso

logger = logging.getLogger("redpen.api")


def rename_legacy_to_remarks(conn: sqlite3.Connection) -> None:
    """Переименовать annotations/* в remarks/* на базе, созданной до 2026-08-29.

    Одна транзакция: падение посреди откатывает всё, и API просто не поднимется
    на полупереименованной базе. Идемпотентна — на уже мигрированной (или
    пустой) базе выходит сразу.

    Индексы с новыми именами создаст штатный DDL и _add_missing_columns(); здесь
    важно снять старые, иначе они переживут переименование таблицы и останутся
    висеть под прежними именами.
    """
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "annotations" not in tables:
        return

    # Ревью-подсистему удалили как неподключённую (2026-08-21), в DDL её нет.
    # Таблицу сносим только если она действительно пуста; иначе переименовываем
    # и оставляем разбираться человеку.
    reviews_rows = 0
    if "annotation_reviews" in tables:
        reviews_rows = conn.execute(
            "SELECT COUNT(*) FROM annotation_reviews").fetchone()[0]

    conn.execute("PRAGMA foreign_keys=off")
    # Чтобы RENAME TO переписал ссылку FK в remark_tags, а не оставил её
    # указывать на исчезнувшее имя.
    conn.execute("PRAGMA legacy_alter_table=off")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE annotations RENAME TO remarks")
        conn.execute("ALTER TABLE remarks RENAME COLUMN ann_id TO remark_id")
        conn.execute("ALTER TABLE remarks RENAME COLUMN ann_type TO kind")
        conn.execute("ALTER TABLE annotation_tags RENAME TO remark_tags")
        conn.execute("ALTER TABLE remark_tags RENAME COLUMN annotation_pk TO remark_pk")
        conn.execute("ALTER TABLE annotation_history RENAME TO remark_history")
        conn.execute("ALTER TABLE remark_history RENAME COLUMN ann_id TO remark_id")
        for legacy, current in remark_kinds.LEGACY_KINDS.items():
            conn.execute("UPDATE remarks SET kind = ? WHERE kind = ?", (current, legacy))
        for index in (
            "idx_annotations_page",
            "idx_annotation_tags_tag",
            "idx_annotations_category",
            "idx_annotations_category_source",
            "idx_history_ann",
            "idx_history_actor",
            "idx_history_run",
            "idx_reviews_ann",
        ):
            conn.execute(f"DROP INDEX IF EXISTS {index}")
        if "annotation_reviews" in tables:
            if reviews_rows:
                conn.execute("ALTER TABLE annotation_reviews RENAME TO remark_reviews")
                conn.execute("ALTER TABLE remark_reviews RENAME COLUMN ann_id TO remark_id")
            else:
                conn.execute("DROP TABLE annotation_reviews")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=on")
    logger.info(
        "schema: annotations -> remarks (reviews rows=%s)", reviews_rows
    )


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Догоняющие ALTER-ы для баз, созданных до появления колонки.

    CREATE TABLE IF NOT EXISTS ничего не добавляет в уже существующую таблицу,
    поэтому новые колонки заводим здесь. Дефолт 'other' («Прочее») означает,
    что старые строки не ломаются: категория у них просто не проставлена.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(remarks)")}
    if "category" not in columns:
        conn.execute(
            "ALTER TABLE remarks ADD COLUMN category TEXT NOT NULL DEFAULT 'other'"
        )
    if "category_source" not in columns:
        conn.execute(
            "ALTER TABLE remarks ADD COLUMN category_source TEXT NOT NULL DEFAULT 'default'"
        )
    if "category_set_by" not in columns:
        conn.execute(
            "ALTER TABLE remarks ADD COLUMN category_set_by INTEGER REFERENCES users(id)"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_remarks_category ON remarks(category)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_remarks_category_source "
        "ON remarks(doc_id, category_source)"
    )

    users = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if "sub_hash" not in users:
        conn.execute("ALTER TABLE users ADD COLUMN sub_hash TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_sub_hash "
            "ON users(sub_hash) WHERE sub_hash IS NOT NULL"
        )
    if "kind" not in users:
        conn.execute("ALTER TABLE users ADD COLUMN kind TEXT NOT NULL DEFAULT 'human'")
    if "display_name" not in users:
        conn.execute("ALTER TABLE users ADD COLUMN display_name TEXT")

    hist = {row["name"] for row in conn.execute("PRAGMA table_info(remark_history)")}
    for column, ddl in (
        ("rev_no", "rev_no INTEGER"),
        ("parent_rev_id", "parent_rev_id INTEGER"),
        ("agent_run_id", "agent_run_id INTEGER"),
        ("summary", "summary TEXT"),
        # Состав изменения. Существующие строки остаются с NULL: заполняет их
        # scripts/api/backfill_history_changes.py, а не старт API — на проде
        # тысячи ревизий, и разовая операция не должна тормозить запуск.
        ("changes", "changes TEXT"),
    ):
        if column not in hist:
            conn.execute(f"ALTER TABLE remark_history ADD COLUMN {ddl}")
    # На remark_history не было ни одного индекса, а на неё завязаны история
    # замечания, «мои правки» и лента изменений — три главных экрана редактора.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_remark_history_target "
        "ON remark_history(doc_id, page_num, remark_id, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_remark_history_actor "
        "ON remark_history(author_id, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_remark_history_run "
        "ON remark_history(agent_run_id, id)"
    )


def _retire_reviewer_role(conn: sqlite3.Connection) -> None:
    """Упразднить роль `reviewer` (2026-08-31).

    Роль обещала «принимает чужие черновики и предложения категорий», но ни
    одна ветка кода никогда не давала ей ничего сверх редакторских прав, а
    кабинет её и вовсе не пускал: `viewer < editor < reviewer < admin` была
    лестницей на бумаге. Оставлять значение, которое ничего не значит, — способ
    однажды выдать его человеку и удивиться.

    Идёт после `executescript`: колонка `role` к этому моменту уже есть. Не
    путать с `rename_legacy_to_remarks`, который обязан идти строго до.
    """
    # Колонки проверяем: сюда попадают и базы старше самой роли, где `role`
    # ещё нет (её добавляет DDL выше только для новых таблиц).
    def has_role(table):
        return any(row["name"] == "role"
                   for row in conn.execute("PRAGMA table_info(%s)" % table))

    if has_role("users"):
        conn.execute("UPDATE users SET role = 'editor' WHERE role = 'reviewer'")
    # Невыбранные приглашения тоже: код уже у человека на руках, и войти по
    # нему он должен редактором, а не получить 400.
    if has_role("invites"):
        conn.execute(
            "UPDATE invites SET role = 'editor' WHERE role = 'reviewer' AND used_at IS NULL"
        )


def _migrate_statuses_to_archived(conn: sqlite3.Connection) -> None:
    """Перевести status='deleted' → 'archived' (2026-09).

    Мягкое удаление всегда и было архивом — обратимым, скрытым отовсюду, но не
    стёртым. Отдельным значением его делает то, что теперь рядом появилось
    настоящее удаление (`purge_remark`), и слово «удалён» больше не должно
    значить «убран, но цел».

    Идёт после `executescript`, тем же приёмом, что и `_retire_reviewer_role`.
    Не путать с `rename_legacy_to_remarks`, который обязан идти строго до DDL.

    Журнал ревизий не трогаем: старые снапшоты со `status='deleted'`
    нормализуются на чтении там же, где и легаси-имена полей (см.
    `normalize_snapshot`, `remark_actions.diff_snapshots`).
    """
    if any(row["name"] == "status"
           for row in conn.execute("PRAGMA table_info(remarks)")):
        conn.execute(
            "UPDATE remarks SET status = 'archived' WHERE status = 'deleted'"
        )


def split_survey_sessions_pre(conn: sqlite3.Connection) -> None:
    """Первая половина разделения «псевдоним ↔ сессия» (2026-09-01).

    До этой правки строка `survey_respondents` была и тем, и другим: заход
    заводил нового респондента, и вернувшемуся человеку заново раздавали уже
    оценённое. Теперь респондент — псевдоним, а заход — строка
    `survey_sessions`.

    Здесь только уводим старые таблицы в сторону; переливает данные
    `_split_survey_sessions_post`. Разделение на две половины избавляет от
    дубля DDL: новые таблицы создаст штатный `executescript` между ними.
    Поэтому эта половина обязана идти строго до него — иначе
    `CREATE TABLE IF NOT EXISTS survey_respondents` увидит старую таблицу и
    промолчит, оставив базу в прежней форме.

    Идемпотентна: на новой (и на пустой) базе выходит сразу.
    """
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "survey_respondents" not in tables or "_survey_respondents_old" in tables:
        return
    columns = {row["name"] for row in conn.execute(
        "PRAGMA table_info(survey_respondents)")}
    if "token_hash" not in columns:
        return  # уже новая форма
    conn.execute("ALTER TABLE survey_respondents RENAME TO _survey_respondents_old")
    if "survey_ratings" in tables:
        conn.execute("ALTER TABLE survey_ratings RENAME TO _survey_ratings_old")
    # Индексы переезжают вместе с таблицей и остаются висеть под прежними
    # именами — снимаем, штатный DDL заведёт их заново на новых таблицах.
    conn.execute("DROP INDEX IF EXISTS idx_survey_ratings_target")
    conn.commit()


def _split_survey_sessions_post(conn: sqlite3.Connection) -> None:
    """Вторая половина разделения «псевдоним ↔ сессия»: переливка.

    Идёт после `executescript` — новые таблицы к этому моменту созданы. Каждая
    старая строка респондента становится сессией (токен у неё свой), а
    одинаковые псевдонимы схлопываются в одного респондента: в этом и была
    правка. Заодно ответы переезжают в `survey_answers` (`scale` -> `question`,
    к числу добавлен текст) -- отдельной миграции для этого не нужно: обе
    правки застают базу в одной и той же прежней форме. Коллизий уникальности при переливке ответов не бывает — ключ
    посессионный, а сессия ровно одна на старую строку.

    Не путать с `split_survey_sessions_pre`, который обязан идти строго до DDL.
    """
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "_survey_respondents_old" not in tables:
        return

    old_rows = conn.execute(
        "SELECT id, pseudonym, token_hash, created_at, last_seen_at "
        "FROM _survey_respondents_old ORDER BY id"
    ).fetchall()

    respondent_by_name: Dict[str, int] = {}
    session_by_old_id: Dict[int, int] = {}
    for row in old_rows:
        name = row["pseudonym"]
        if name not in respondent_by_name:
            cur = conn.execute(
                "INSERT INTO survey_respondents (pseudonym, created_at, last_seen_at) "
                "VALUES (?, ?, ?)",
                (name, row["created_at"], row["last_seen_at"]),
            )
            respondent_by_name[name] = cur.lastrowid
        else:
            # Границы обоих заходов: начало — самое раннее, активность — самая
            # поздняя. Строки идут по возрастанию id, то есть по времени.
            conn.execute(
                "UPDATE survey_respondents SET last_seen_at = ? WHERE id = ? "
                "AND (last_seen_at IS NULL OR last_seen_at < ?)",
                (row["last_seen_at"], respondent_by_name[name], row["last_seen_at"]),
            )
        cur = conn.execute(
            "INSERT INTO survey_sessions (respondent_id, token_hash, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?)",
            (respondent_by_name[name], row["token_hash"], row["created_at"],
             row["last_seen_at"]),
        )
        session_by_old_id[row["id"]] = cur.lastrowid

    if "_survey_ratings_old" in tables:
        for row in conn.execute(
            "SELECT respondent_id, doc_id, page_num, remark_id, scale, value, "
            "created_at, updated_at FROM _survey_ratings_old ORDER BY id"
        ).fetchall():
            session_id = session_by_old_id.get(row["respondent_id"])
            if session_id is None:
                # Ответ без респондента: внешнего ключа на рабочем соединении
                # нет, так что теоретически возможен. Переносить его некуда и
                # незачем — он и в сводке ничей.
                continue
            # scale -> question: до 2026-09-01 ответом могло быть только
            # число, и колонка называлась по единственному своему содержимому.
            # Открытых ответов в переносимых данных нет по построению.
            conn.execute(
                "INSERT INTO survey_answers (respondent_id, session_id, doc_id, "
                "page_num, remark_id, question, value, created_at, updated_at) "
                "VALUES ((SELECT respondent_id FROM survey_sessions WHERE id = ?), "
                "?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, session_id, row["doc_id"], row["page_num"],
                 row["remark_id"], row["scale"], row["value"],
                 row["created_at"], row["updated_at"]),
            )
        conn.execute("DROP TABLE _survey_ratings_old")
    conn.execute("DROP TABLE _survey_respondents_old")
    conn.commit()


def _backfill_revision_numbers(conn: sqlite3.Connection) -> None:
    """Проставить rev_no/parent_rev_id ревизиям, записанным до их появления.

    Нумерация выводится из порядка id внутри (doc_id, page_num, remark_id): id —
    автоинкремент, то есть порядок записи, и он надёжнее created_at (метки
    времени огрубляются, а у импорта они и вовсе одинаковые в пределах пакета).
    Идемпотентно: трогает только строки с NULL."""
    if conn.execute(
        "SELECT 1 FROM remark_history WHERE rev_no IS NULL LIMIT 1"
    ).fetchone() is None:
        return
    rows = conn.execute(
        "SELECT id, doc_id, page_num, remark_id FROM remark_history "
        "ORDER BY doc_id, page_num, remark_id, id"
    ).fetchall()
    updates = []
    key = None
    rev_no = 0
    parent = None
    for row in rows:
        row_key = (row["doc_id"], row["page_num"], row["remark_id"])
        if row_key != key:
            key, rev_no, parent = row_key, 0, None
        rev_no += 1
        updates.append((rev_no, parent, row["id"]))
        parent = row["id"]
    conn.executemany(
        "UPDATE remark_history SET rev_no = ?, parent_rev_id = ? WHERE id = ?",
        updates,
    )


Migration = Tuple[str, Callable[[sqlite3.Connection], None]]

#: Строго до DDL: эти миграции переименовывают таблицы, а CREATE TABLE IF NOT
#: EXISTS на старой базе создал бы под новым именем пустышку.
BEFORE_DDL: List[Migration] = [
    ("2026-08-29-annotations-to-remarks", rename_legacy_to_remarks),
    ("2026-09-01-survey-sessions-pre", split_survey_sessions_pre),
]

#: После DDL: недостающие таблицы уже созданы.
AFTER_DDL: List[Migration] = [
    ("2026-08-21-missing-columns", _add_missing_columns),
    ("2026-08-21-revision-numbers", _backfill_revision_numbers),
    ("2026-08-31-retire-reviewer", _retire_reviewer_role),
    ("2026-09-01-deleted-to-archived", _migrate_statuses_to_archived),
    ("2026-09-01-survey-sessions-post", _split_survey_sessions_post),
]


def apply(conn: sqlite3.Connection, migrations: List[Migration]) -> None:
    """Выполнить те миграции списка, которых в этой базе ещё не было.

    Миграция и отметка о ней фиксируются по одной: упавшая не отменяет
    предыдущих и повторится при следующем старте."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    done = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
    for name, migrate in migrations:
        if name in done:
            continue
        migrate(conn)
        conn.execute("INSERT INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                     (name, now_iso()))
        conn.commit()
        logger.info("schema: migration %s applied", name)
