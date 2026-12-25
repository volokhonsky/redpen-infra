"""Схема базы: DDL и порядок подъёма. Сами миграции — в migrations.py."""

import config
from store import connection, migrations, people

DDL = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  google_sub TEXT UNIQUE,
  email TEXT UNIQUE,
  name TEXT,
  picture_url TEXT,
  role TEXT NOT NULL DEFAULT 'viewer',
  created_at TEXT NOT NULL,
  last_login_at TEXT,
  -- Актор бывает двух видов: человек и агент. Правки агента ничем
  -- не хуже человеческих, но авторство у них разное по природе:
  -- у агента за правкой стоит прогон с версией промпта (agent_runs).
  kind TEXT NOT NULL DEFAULT 'human',
  display_name TEXT,
  -- HMAC(IDENTITY_PEPPER, google_sub). Ни email, ни имени, ни аватара:
  -- см. docs/anonymity-model.md. `sub` сам по себе непрозрачен, а с
  -- перцем, которого нет в бэкапе, хеш ни к кому не привязывается.
  sub_hash TEXT UNIQUE
);
-- Прогон агента: что именно и с каким промптом породило правку.
-- Без этой таблицы «автор» машинной правки — просто токен, и вопрос
-- «откуда взялась эта формулировка» остаётся без ответа.
CREATE TABLE IF NOT EXISTS agent_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_id INTEGER NOT NULL REFERENCES users(id),
  agent_name TEXT NOT NULL,
  agent_version TEXT NOT NULL,
  model TEXT,
  prompt_path TEXT,
  prompt_sha256 TEXT,
  params_json TEXT,
  doc_id TEXT,
  section_id TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  notes TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_actor
  ON agent_runs(actor_id, id);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  csrf TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
-- Приглашение: одноразовый код, выданный вне системы. Заменил
-- editor_allowlist по email — тот хранил личности открытым текстом
-- в БД, которая ежедневно уезжает в бэкап.
CREATE TABLE IF NOT EXISTS invites (
  code_hash TEXT PRIMARY KEY,
  role TEXT NOT NULL DEFAULT 'editor',
  note TEXT,
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  expires_at TEXT,
  used_at TEXT,
  used_by INTEGER REFERENCES users(id)
);
-- Историческая таблица: заполнялась email-ами до перехода на инвайты.
-- Оставлена, пока scripts/api/scrub_identities.py не отработает на проде.
CREATE TABLE IF NOT EXISTS editor_allowlist (
  email TEXT PRIMARY KEY,
  role TEXT NOT NULL DEFAULT 'editor',
  added_by TEXT,
  added_at TEXT NOT NULL
);
-- Параграф учебника. Источник — manifest metadata.json
-- (chapters[].sections[]), заливается scripts/api/import_sections.py:
-- API не читает контент-файлы, а работа ведётся именно параграфами,
-- поэтому диапазоны страниц лежат рядом с замечаниями.
CREATE TABLE IF NOT EXISTS sections (
  doc_id TEXT NOT NULL,
  section_id TEXT NOT NULL,
  chapter_id TEXT,
  chapter_title TEXT,
  title TEXT NOT NULL,
  page_start INTEGER,
  page_end INTEGER,
  sort_order INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (doc_id, section_id)
);
CREATE INDEX IF NOT EXISTS idx_sections_range
  ON sections(doc_id, page_start, page_end);
CREATE TABLE IF NOT EXISTS remarks (
  rowid_pk INTEGER PRIMARY KEY AUTOINCREMENT,
  remark_id TEXT NOT NULL,
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  coord_x INTEGER,
  coord_y INTEGER,
  status TEXT NOT NULL DEFAULT 'published',
  category TEXT NOT NULL DEFAULT 'other',
  category_source TEXT NOT NULL DEFAULT 'default',
  category_set_by INTEGER REFERENCES users(id),
  author_id INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(doc_id, page_num, remark_id)
);
CREATE INDEX IF NOT EXISTS idx_remarks_page ON remarks(doc_id, page_num);
CREATE TABLE IF NOT EXISTS remark_tags (
  remark_pk INTEGER NOT NULL REFERENCES remarks(rowid_pk) ON DELETE CASCADE,
  tag TEXT NOT NULL,
  UNIQUE(remark_pk, tag)
);
CREATE INDEX IF NOT EXISTS idx_remark_tags_tag ON remark_tags(tag);
-- Журнал ревизий. Строка в remarks — это материализованная
-- «голова» последней ревизии; вся история правок живёт здесь.
CREATE TABLE IF NOT EXISTS remark_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  remark_id TEXT NOT NULL,
  action TEXT NOT NULL,
  snapshot TEXT NOT NULL,
  author_id INTEGER,
  created_at TEXT NOT NULL,
  rev_no INTEGER,
  parent_rev_id INTEGER,
  agent_run_id INTEGER,
  summary TEXT,
  -- Состав изменения: JSON-массив токенов remark_actions.ACTIONS.
  -- NULL означает «не вычислено» (ревизии до появления колонки).
  changes TEXT
);
-- Оценки и комментарии — рабочие данные редактора. Они не меняют
-- строку в remarks и потому не являются ревизиями: rev_no не должен
-- сдвигаться от того, что кто-то поставил оценку, иначе «версия 3»
-- перестанет быть ссылкой. В статику они не попадают никогда
-- (publisher._render_item перечисляет поля явно).
CREATE TABLE IF NOT EXISTS remark_ratings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  remark_id TEXT NOT NULL,
  scale TEXT NOT NULL,
  value INTEGER NOT NULL,
  rater_id INTEGER NOT NULL REFERENCES users(id),
  note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(doc_id, page_num, remark_id, scale, rater_id)
);
CREATE INDEX IF NOT EXISTS idx_remark_ratings_target
  ON remark_ratings(doc_id, page_num, remark_id);
CREATE INDEX IF NOT EXISTS idx_remark_ratings_rater
  ON remark_ratings(rater_id, id);
CREATE TABLE IF NOT EXISTS remark_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  remark_id TEXT NOT NULL,
  author_id INTEGER NOT NULL REFERENCES users(id),
  body TEXT NOT NULL,
  -- Ответ в треде. NULL — корень треда; ответ на ответ запрещён
  -- (см. add_note): один уровень покрывает рабочее обсуждение и не
  -- требует рекурсивного рендера.
  parent_id INTEGER REFERENCES remark_notes(id),
  resolved_at TEXT,
  resolved_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_remark_notes_target
  ON remark_notes(doc_id, page_num, remark_id, id);
CREATE INDEX IF NOT EXISTS idx_remark_notes_author
  ON remark_notes(author_id, id);

-- ===== ОПРОС: ПУЛ, РЕСПОНДЕНТЫ, ОТВЕТЫ =====
--
-- Опрос (`/survey/`) спрашивает у людей вне закрытого круга то, на
-- что круг ответить не может: интересен ли факт и можно ли
-- предъявлять замечание в такой формулировке. К статике всё это
-- отношения не имеет — как и оценки участников, наружу не выходит.

-- Что вынесено на оценку. Отдельная таблица, а не тег: теги
-- рендерятся в redpen-page-data и в читательские фильтры, и
-- служебная метка уехала бы к читателю.
CREATE TABLE IF NOT EXISTS rating_pool (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  remark_id TEXT NOT NULL,
  added_by INTEGER REFERENCES users(id),
  added_at TEXT NOT NULL,
  UNIQUE(doc_id, page_num, remark_id)
);

-- Респондент опроса -- это псевдоним, а один заход под ним --
-- сессия (survey_sessions ниже). Разведены они с 2026-09-01: пока
-- каждый заход заводил своего респондента, вернувшемуся человеку
-- заново раздавали то, что он уже оценил. Цена решения названа в
-- docs/anonymity-model.md: имя без секрета, и назваться чужим
-- псевдонимом может кто угодно.
--
-- В `users` респондент намеренно не заводится: users -- это круг
-- участников, вход в него по приглашению, и пополнять его с улицы
-- значило бы стереть границу, ради которой приглашения заведены.
-- Отсюда и отдельная таблица ответов ниже.
--
-- Псевдоним хранится как введён: префикс `anonymous:` приписывается
-- на чтении (survey_author) и потому не подделывается вводом.
-- Подпись сравнивается посимвольно, как введена (пробелы по краям
-- и внутри схлопывает `normalize_pseudonym`). «Пётр» и «пётр» —
-- разные люди: правила, по которому одно написание значит то же,
-- что другое, нет, а сводить их значило бы отдавать одному
-- человеку ответы другого.
CREATE TABLE IF NOT EXISTS survey_respondents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pseudonym TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  last_seen_at TEXT
);

-- Один заход. От токена в базе остаётся только хеш -- как от кода
-- приглашения.
CREATE TABLE IF NOT EXISTS survey_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  respondent_id INTEGER NOT NULL REFERENCES survey_respondents(id),
  token_hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  last_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_survey_sessions_respondent
  ON survey_sessions(respondent_id);

-- Ответ респондента: одна строка на «заход + вопрос» по одному
-- замечанию. Вопрос (`question`) описан в rating_scales.py; ответ --
-- либо число (шкала меры или решение «публиковать ли»), либо
-- свободный текст (что бы вы сказали автору замечания). CHECK
-- запрещает строку, не несущую ни того, ни другого.
--
-- Ключ уникальности посессионный: два захода одного псевдонима,
-- добравшиеся до одного замечания, оставляют две строки -- лента
-- показывает события, а не сводку. Повтор при этом маловероятен:
-- pool_pick не раздаёт уже отвеченное под этой подписью. Сводка
-- (survey_results) сводит числовой голос к псевдониму, беря
-- последний ответ; открытые ответы она показывает все -- текст не
-- усредняется, и терять формулировку ради аккуратности таблицы
-- незачем.
--
-- respondent_id продублирован намеренно: и раздача (pool_pick), и
-- сводка спрашивают «что уже сказал этот псевдоним», и join через
-- сессии в каждом таком запросе был бы лишним.
CREATE TABLE IF NOT EXISTS survey_answers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  respondent_id INTEGER NOT NULL REFERENCES survey_respondents(id),
  session_id INTEGER NOT NULL REFERENCES survey_sessions(id),
  doc_id TEXT NOT NULL,
  page_num TEXT NOT NULL,
  remark_id TEXT NOT NULL,
  question TEXT NOT NULL,
  value INTEGER,
  text TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(session_id, doc_id, page_num, remark_id, question),
  CHECK (value IS NOT NULL OR text IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_survey_answers_target
  ON survey_answers(doc_id, page_num, remark_id);
CREATE INDEX IF NOT EXISTS idx_survey_answers_respondent
  ON survey_answers(respondent_id);
"""


def init_db() -> None:
    """Открыть базу, создать недостающее, догнать миграции. Идемпотентна."""
    conn = connection.open_database(config.DB_PATH)
    with connection.lock:
        # Строго до DDL: в нём есть CREATE TABLE IF NOT EXISTS remarks, и на
        # старой базе он создал бы пустышку, после чего ALTER TABLE annotations
        # RENAME TO remarks упал бы, а API не поднялся. С таблицами опроса то же.
        migrations.apply(conn, migrations.BEFORE_DDL)
        conn.executescript(DDL)
        migrations.apply(conn, migrations.AFTER_DDL)
        conn.commit()
    people.ensure_bootstrap_invite()
