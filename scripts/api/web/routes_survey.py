"""Опрос: анонимные респонденты, пул, результаты."""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

import db
import rating_scales
from web import access, validation

router = APIRouter()
logger = logging.getLogger("redpen.api")


#
# Опрос спрашивает у людей вне закрытого круга то, на что круг ответить не
# может: интересен ли факт и можно ли предъявлять замечание в такой
# формулировке. Как и оценки участников, ни один маршрут ниже не вызывает
# publish_page — в статику опрос не попадает никогда.
#
# Респондент опознаётся токеном в заголовке `X-Survey-Token`, а не кукой.
# Кука потребовала бы CSRF-защиты; токен, недоступный чужому сайту, снимает
# вопрос целиком. В базе от токена остаётся только хеш.
# Модель субъекта — docs/anonymity-model.md, «Анонимные респонденты опроса».


async def require_respondent(request: Request) -> Dict[str, Any]:
    """FastAPI dependency: сессия опроса по токену или 401.

    В объекте и `sessionId` (этот заход), и `respondentId` (псевдоним): ответ
    пишется на заход, а «что уже оценено» считается по псевдониму.
    """
    session = db.get_session_by_token(request.headers.get("X-Survey-Token"))
    if not session:
        raise HTTPException(status_code=401, detail="survey session required")
    return session


@router.post("/api/survey/session")
def create_survey_session(body: Dict[str, Any]):
    """Начать заход: назваться псевдонимом и получить токен сессии.

    Единственный маршрут в системе, который заводит субъекта без приглашения.
    Ничего, кроме псевдонима и хеша токена, при этом не записывается.

    Тот же псевдоним — тот же респондент: заход под уже известным именем
    продолжает опрос, а не начинает его заново (`returning: true`).
    """
    try:
        respondent = db.start_survey_session(body.get("pseudonym"))
    except db.SurveyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # В журнал — только идентификатор сессии: псевдоним это подпись человека,
    # ей в логах не место.
    logger.info("survey session created session_id=%s returning=%s",
                respondent["sessionId"], respondent["returning"])
    # Вопросы отдаются здесь же. Заводить для них анонимный маршрут не нужно, а
    # переписывать словарь в опроснике — тем более: у описания ровно один
    # источник (rating_scales), и он должен остаться единственным. В списке и
    # шкалы, и открытые вопросы: у каждого пункта `answer` говорит, рисовать
    # кнопки или поле ввода.
    return dict(respondent, questions=rating_scales.describe_survey())


@router.get("/api/survey/batch")
def get_survey_batch(limit: int = db.SURVEY_BATCH_SIZE,
                           respondent: Dict[str, Any] = Depends(require_respondent)):
    """Очередная порция замечаний: случайные из пула, которых этот респондент
    ещё не оценивал.

    Отдаются одни адреса. Текст замечания опросник берёт с обычной читательской
    страницы (`?only=<id>`) — второго пути к тексту, да ещё анонимного, заводить
    не нужно.
    """
    limit = max(1, min(limit, db.MAX_SURVEY_BATCH_SIZE))
    # По псевдониму, а не по заходу: вернувшемуся то, что он уже оценил, не
    # показываем.
    batch = db.pool_pick(respondent["respondentId"], limit=limit)
    # Вопросы прилагаются и здесь: вкладку могли перезагрузить посреди опроса,
    # и тогда ответа `/session` со словарём у опросника уже нет. `tail` — что
    # это уже весь непросмотренный остаток (его показывают целиком, и человека
    # об этом предупреждают).
    return {"items": batch["items"], "remaining": batch["remaining"],
            "tail": batch["remaining"] <= limit,
            "author": respondent["author"],
            "questions": rating_scales.describe_survey()}


@router.put("/api/survey/ratings")
def put_survey_rating(body: Dict[str, Any],
                            respondent: Dict[str, Any] = Depends(require_respondent)):
    """Ответы по одному замечанию — все вопросы одним вызовом.

    Карточка опроса оценивается целиком, и разбивать её на несколько запросов
    значило бы допускать наполовину заполненные ответы там, где половины не
    бывает. Незаполненную шкалу можно не присылать; пустой ответ — 400.

    Открытый вопрос (`comment`) необязателен, и семантика у него как у тегов в
    остальном проекте: **ключа нет — не трогать, `""` — стереть**. Текст без
    единой оценки — тоже 400: карточка оценивается целиком, и одинокий
    комментарий не дал бы ни строки в сводку (клиент до такой отправки не
    доводит).
    """
    doc_id = str(body.get("docId") or "")
    page_key = str(body.get("pageKey") or body.get("pageNum") or "")
    remark_id = str(body.get("remarkId") or "")
    page_num_str = validation.remark_target(doc_id, page_key, remark_id)
    if not db.pool_contains(doc_id, page_num_str, remark_id):
        # Отвечать можно только на то, что вынесено на оценку: иначе опрос
        # превращается в анонимную запись по любому адресу.
        raise HTTPException(status_code=403, detail="remark is not in the rating pool")

    values: Dict[str, int] = {}
    for scale in rating_scales.names():
        if body.get(scale) is None:
            continue
        try:
            values[scale] = rating_scales.normalize_value(scale, body.get(scale))
        except rating_scales.ScaleError as exc:
            raise HTTPException(status_code=400, detail=f"{scale}: {exc}")

    texts: Dict[str, Optional[str]] = {}
    for question in rating_scales.open_names():
        if question not in body:
            continue
        try:
            texts[question] = rating_scales.normalize_text(question, body.get(question))
        except rating_scales.ScaleError as exc:
            raise HTTPException(status_code=400, detail=f"{question}: {exc}")

    if not values:
        raise HTTPException(status_code=400, detail="no answers given")

    for scale, value in values.items():
        db.set_survey_answer(respondent["respondentId"], respondent["sessionId"],
                             doc_id, page_num_str, remark_id, scale, value=value)
    for question, text in texts.items():
        if text is None:
            db.delete_survey_answer(respondent["sessionId"], doc_id, page_num_str,
                                    remark_id, question)
        else:
            db.set_survey_answer(respondent["respondentId"], respondent["sessionId"],
                                 doc_id, page_num_str, remark_id, question, text=text)
    return {"saved": sorted(values) + sorted(q for q, t in texts.items() if t is not None),
            "docId": doc_id, "pageNum": page_num_str, "remarkId": remark_id}


@router.get("/api/survey/pool")
def get_survey_pool(docId: Optional[str] = None, limit: int = 200, offset: int = 0,
                          user: Dict[str, Any] = Depends(access.require_editor_read)):
    """Пул — редакторская работа: положить замечание на оценку решает тот, кто
    его читает. Админской остаётся сводка ответов (`/api/survey/results`):
    агрегированные мнения анонимных респондентов ближе к персональным данным,
    чем к содержанию разбора (docs/anonymity-model.md)."""
    if docId is not None and not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    return db.pool_list(doc_id=docId, limit=max(1, min(limit, 500)), offset=max(0, offset))


@router.post("/api/survey/pool")
def add_to_survey_pool(body: Dict[str, Any],
                             user: Dict[str, Any] = Depends(access.require_editor)):
    """Вынести замечание на оценку. Повтор — не ошибка."""
    page_num_str = validation.remark_target(str(body.get("docId") or ""),
                                  str(body.get("pageKey") or body.get("pageNum") or ""),
                                  str(body.get("remarkId") or ""))
    item = db.pool_add(str(body.get("docId")), page_num_str,
                       str(body.get("remarkId")), added_by=user["userId"])
    return {"item": item}


@router.delete("/api/survey/pool/{docId}/{pageKey}/{remarkId}")
def remove_from_survey_pool(docId: str, pageKey: str, remarkId: str,
                                  user: Dict[str, Any] = Depends(access.require_editor)):
    """Убрать из раздачи. Уже полученные ответы остаются: снять вопрос и
    стереть ответы — разные действия, и второе здесь не подразумевается."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validation.validate_page_key(pageKey)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageKey")
    if not db.pool_remove(docId, page_num_str, remarkId):
        raise HTTPException(status_code=404, detail="not in the rating pool")
    return {"removed": True}


@router.get("/api/survey/results")
def get_survey_results(docId: Optional[str] = None, limit: int = 100, offset: int = 0,
                             user: Dict[str, Any] = Depends(access.require_admin)):
    """Таблица результатов. Считается по ответам, а не по пулу: замечание могли
    снять с раздачи, но полученные ответы от этого не исчезли."""
    if docId is not None and not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    return db.survey_results(doc_id=docId, limit=max(1, min(limit, 200)),
                             offset=max(0, offset))


@router.get("/api/survey/respondents")
def get_survey_respondents(limit: int = 100, offset: int = 0,
                                 user: Dict[str, Any] = Depends(access.require_admin)):
    """Кто отвечал: псевдонимы со счётчиками заходов и ответов.

    Админский, как и сводка: список отвечавших ближе к персональным данным,
    чем к содержанию разбора (docs/anonymity-model.md).
    """
    return db.list_respondents(limit=max(1, min(limit, 200)), offset=max(0, offset))


@router.get("/api/survey/respondents/{respondentId}/sessions")
def get_survey_sessions(respondentId: int,
                              user: Dict[str, Any] = Depends(access.require_admin)):
    """Заходы одного псевдонима."""
    return {"items": db.list_survey_sessions(respondentId)}


@router.delete("/api/survey/sessions/{sessionId}")
def delete_survey_session(sessionId: int,
                                user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Стереть один заход вместе с его ответами. Только админ, необратимо.

    Псевдоним остаётся: у него могли быть другие заходы. Токен стёртой сессии
    перестаёт работать — открытая вкладка опросника получит 401 и вернётся на
    экран имени.
    """
    deleted = db.delete_survey_session(sessionId)
    if deleted is None:
        raise HTTPException(status_code=404, detail="session not found")
    logger.info("SURVEY PURGE session=%s answers=%s by=%s",
                sessionId, deleted["answers"], user["userId"])
    return {"deleted": deleted}


@router.delete("/api/survey/respondents/{respondentId}")
def delete_survey_respondent(respondentId: int,
                                   user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Стереть псевдоним целиком: все заходы и все ответы. Только админ,
    необратимо."""
    deleted = db.delete_respondent(respondentId)
    if deleted is None:
        raise HTTPException(status_code=404, detail="respondent not found")
    # Без псевдонима: это подпись человека, ей в логах не место.
    logger.info("SURVEY PURGE respondent=%s sessions=%s answers=%s by=%s",
                respondentId, deleted["sessions"], deleted["answers"], user["userId"])
    return {"deleted": deleted}
