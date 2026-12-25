"""Вход в хранилище: `db.<имя>`. Сам код — в пакете store/, по модулю на тему.

Здесь только перечень имён, чтобы вызовы `db.…` не зависели от раскладки. Новому
коду лучше брать модуль напрямую (`from store import survey`). Подменять в тестах
нужно имя в модуле store: подмена здесь видна лишь тем, кто зовёт через `db`."""

import _paths  # noqa: F401  (раньше всех: store берёт модули из scripts/)
from store.agent_runs import (  # noqa: F401
    finish_agent_run, list_agent_runs, list_run_revisions, plan_agent_run_revert,
    start_agent_run,
)
from store.connection import (  # noqa: F401
    BUSY_TIMEOUT_MS, close, get_connection, is_open, lock, now_iso, open_database,
)
from store.feedback import (  # noqa: F401
    DELETED_NOTE_BODY, MAX_NOTE_BODY, NoteError, add_note, clear_rating, count_open_notes,
    delete_note, edit_note, get_note, list_notes, list_ratings, normalize_note_body,
    resolve_note, set_rating, summarize_ratings,
)
from store.people import (  # noqa: F401
    IdentityError, SESSION_TTL_SECONDS, create_invite, create_session, delete_session,
    ensure_bootstrap_invite, generate_invite_code, get_or_create_agent_actor, get_session,
    get_user_by_id, hash_invite_code, hash_subject, list_invites, list_users,
    login_with_google_sub, retire_user, revoke_invite, set_display_name, set_session_csrf,
    set_user_role,
)
from store.remark_tags import (  # noqa: F401
    CATEGORY_SOURCES, CATEGORY_TAG_PREFIX, DEFAULT_CATEGORY_SOURCE, EXPLICIT_CATEGORY_SOURCE,
    MAX_TAGS_PER_ANNOTATION, MAX_TAG_LENGTH, RESERVED_TAGS, TagError, list_all_tags,
    normalize_category_source, normalize_tag, normalize_tags, read_tags, read_tags_batch,
    set_tags,
)
from store.remarks import (  # noqa: F401
    archive_remark, count_remarks, get_remark, get_stats, list_doc_ids, list_page_drafts,
    list_page_remarks, list_pages, list_remarks, purge_remark, set_category_db, set_status_db,
    set_tags_db, upsert_remark_db,
)
from store.revisions import (  # noqa: F401
    LEGACY_KINDS, RevisionConflict, add_history, get_history_record, head_rev_no,
    head_rev_no_in, insert_history, list_history, normalize_snapshot, page_rev_nos,
)
from store.schema import (  # noqa: F401
    init_db,
)
from store.sections import (  # noqa: F401
    PAGE_IN_SECTION, find_section_for_page, list_sections, replace_sections,
)
from store.survey import (  # noqa: F401
    LAST_SEEN_GRANULARITY_SEC, MAX_PSEUDONYM_LENGTH, MAX_SURVEY_BATCH_SIZE,
    MIN_PSEUDONYM_LENGTH, SURVEY_AUTHOR_PREFIX, SURVEY_BATCH_SIZE, SurveyError, attach_pool,
    delete_respondent, delete_survey_answer, delete_survey_session, get_session_by_token,
    list_respondents, list_survey_answers, list_survey_sessions, normalize_pseudonym, pool_add,
    pool_contains, pool_list, pool_pick, pool_remove, prune_empty_survey_sessions,
    set_survey_answer, start_survey_session, survey_author, survey_results,
)
