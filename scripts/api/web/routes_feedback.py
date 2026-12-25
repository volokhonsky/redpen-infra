"""Оценки, рабочие комментарии и лента замечания."""

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

import db
import rating_scales
import remark_actions
from web import access, validation

router = APIRouter()
logger = logging.getLogger("redpen.api")


@router.get("/api/rating-scales")
def get_rating_scales(user: Dict[str, Any] = Depends(access.require_editor_read)):
    """Какие шкалы существуют и как называются — единственный источник для UI."""
    return {"scales": rating_scales.describe()}


@router.get("/api/remarks/{docId}/{pageKey}/{remarkId}/ratings")
def get_remark_ratings(docId: str, pageKey: str, remarkId: str,
                             user: Dict[str, Any] = Depends(access.require_editor_read)):
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    return {
        "summary": db.summarize_ratings(docId, page_num_str, remarkId,
                                        rater_id=user["userId"]),
        "items": db.list_ratings(docId, page_num_str, remarkId),
    }


@router.put("/api/remarks/{docId}/{pageKey}/{remarkId}/ratings/{scale}")
async def put_remark_rating(docId: str, pageKey: str, remarkId: str, scale: str,
                            request: Request,
                            user: Dict[str, Any] = Depends(access.require_editor)):
    """Поставить или изменить свою оценку по одной шкале.

    Оценка ничего не публикует и ничего не скрывает: кворум удалённой
    ревью-подсистемы не воскрешаем, публикация остаётся явным действием."""
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    body = await validation.json_body(request)
    try:
        scale_name = rating_scales.normalize_scale(scale)
        value = rating_scales.normalize_value(scale_name, body.get("value"))
        note = rating_scales.normalize_note(body.get("note"))
    except rating_scales.ScaleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    rating = db.set_rating(docId, page_num_str, remarkId, scale_name, value,
                           rater_id=user["userId"], note=note)
    logger.info("rating set docId=%s pageKey=%s remarkId=%s scale=%s by=%s",
                docId, page_num_str, remarkId, scale_name, user["userId"])
    return {"rating": rating,
            "summary": db.summarize_ratings(docId, page_num_str, remarkId,
                                            rater_id=user["userId"])}


@router.delete("/api/remarks/{docId}/{pageKey}/{remarkId}/ratings/{scale}")
def delete_remark_rating(docId: str, pageKey: str, remarkId: str, scale: str,
                               user: Dict[str, Any] = Depends(access.require_editor)):
    """Снять свою оценку. Чужие оценки этим маршрутом не трогаются."""
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    try:
        scale_name = rating_scales.normalize_scale(scale)
    except rating_scales.ScaleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not db.clear_rating(docId, page_num_str, remarkId, scale_name, user["userId"]):
        raise HTTPException(status_code=404, detail="rating not found")
    return {"summary": db.summarize_ratings(docId, page_num_str, remarkId,
                                            rater_id=user["userId"])}


@router.get("/api/remarks/{docId}/{pageKey}/{remarkId}/notes")
def get_remark_notes(docId: str, pageKey: str, remarkId: str,
                           user: Dict[str, Any] = Depends(access.require_editor_read)):
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    return {"items": db.list_notes(docId, page_num_str, remarkId),
            "open": db.count_open_notes(docId, page_num_str, remarkId)}


@router.post("/api/remarks/{docId}/{pageKey}/{remarkId}/notes")
async def post_remark_note(docId: str, pageKey: str, remarkId: str, request: Request,
                           user: Dict[str, Any] = Depends(access.require_editor)):
    """Оставить комментарий или ответ на него (`parentId`)."""
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    body = await validation.json_body(request)
    parent_id = body.get("parentId")
    if parent_id is not None and not isinstance(parent_id, int):
        raise HTTPException(status_code=400, detail="parentId must be an integer")
    try:
        note = db.add_note(docId, page_num_str, remarkId, user["userId"],
                           body.get("body"), parent_id=parent_id)
    except db.NoteError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info("note added docId=%s pageKey=%s remarkId=%s by=%s parent=%s",
                docId, page_num_str, remarkId, user["userId"], parent_id)
    return {"note": note}


def _own_note_or_403(note_id: int, user: Dict[str, Any]) -> Dict[str, Any]:
    note = db.get_note(note_id)
    if note is None or note["deleted"]:
        raise HTTPException(status_code=404, detail="note not found")
    if note["authorId"] != user["userId"] and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="not your note")
    return note


@router.patch("/api/notes/{noteId}")
async def patch_note(noteId: int, request: Request,
                     user: Dict[str, Any] = Depends(access.require_editor)):
    """Поправить свой комментарий либо пометить тред решённым.

    Закрыть тред может любой редактор, а не только автор: решение — про работу,
    а не про авторство. Править текст — только автор (или админ).
    """
    body = await validation.json_body(request)
    if "resolved" in body:
        if not isinstance(body["resolved"], bool):
            raise HTTPException(status_code=400, detail="resolved must be a boolean")
        try:
            note = db.resolve_note(noteId, body["resolved"], user["userId"])
        except db.NoteError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if note is None:
            raise HTTPException(status_code=404, detail="note not found")
        return {"note": note}

    if "body" not in body:
        raise HTTPException(status_code=400, detail="body or resolved is required")
    _own_note_or_403(noteId, user)
    try:
        note = db.edit_note(noteId, body["body"])
    except db.NoteError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if note is None:
        raise HTTPException(status_code=404, detail="note not found")
    return {"note": note}


@router.delete("/api/notes/{noteId}")
def delete_note(noteId: int, user: Dict[str, Any] = Depends(access.require_editor)):
    """Мягко удалить свой комментарий: строка остаётся ради связности треда,
    тело затирается."""
    _own_note_or_403(noteId, user)
    note = db.delete_note(noteId)
    if note is None:
        raise HTTPException(status_code=404, detail="note not found")
    return {"note": note}


@router.get("/api/remarks/{docId}/{pageKey}/{remarkId}/timeline")
def get_remark_timeline(docId: str, pageKey: str, remarkId: str,
                              limit: int = 100,
                              user: Dict[str, Any] = Depends(access.require_editor_read)):
    # Проверки на limit не было, а значение уходит и в list_history, и ещё в
    # три выборки, которые потом сливаются и сортируются в памяти.
    """Всё, что происходило с замечанием, одним списком: ревизии, оценки
    участников, ответы опроса, комментарии. Новые сверху.

    Слияние здесь, а не в БД: источники живут в разных таблицах намеренно
    (ревизия — снимок состояния, оценка и комментарий состояния не меняют,
    а ответ опроса приходит от человека вне круга и в `users` не заводится),
    и сводить их в одну таблицу ради удобства чтения значило бы сломать откат.
    """
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=400,
                            detail="limit must be between 1 and 200")
    page_num_str = validation.remark_target(docId, pageKey, remarkId)
    items: List[Dict[str, Any]] = []

    for rev in db.list_history(doc_id=docId, page_num=page_num_str,
                               remark_id=remarkId, limit=limit):
        items.append({
            "kind": "revision",
            "id": rev["id"],
            "actions": rev["changes"],
            "actionLabel": rev["actionLabel"],
            "actorId": rev["authorId"],
            "actorName": rev["authorName"],
            "createdAt": rev["createdAt"],
            "revNo": rev["revNo"],
            "agentRunId": rev["agentRunId"],
            "summary": rev["summary"],
            "text": (rev["snapshot"] or {}).get("text"),
        })

    for rating in db.list_ratings(docId, page_num_str, remarkId):
        items.append({
            "kind": "rating",
            "source": "editor",
            "id": rating["id"],
            "actions": ["rate"],
            "actionLabel": remark_actions.LABELS["rate"],
            "actorId": rating["raterId"],
            "actorName": rating["raterName"],
            # Оценка перезаписывается, и в ленте она стоит по времени последней
            # правки: показывать её на месте первой было бы неверно.
            "createdAt": rating["updatedAt"],
            "scale": rating["scale"],
            "value": rating["value"],
            "note": rating["note"],
        })

    for answer in db.list_survey_answers(docId, page_num_str, remarkId):
        # Числовой ответ и открытый — разные виды событий: первый встаёт в
        # ленту рядом с оценками участников, второй рядом с комментариями.
        # Различает их не вопрос, а то, чем ответили: `value` или `text`.
        if answer["text"] is not None:
            items.append({
                "kind": "note",
                "source": "survey",
                "id": answer["id"],
                "actions": ["note"],
                "actionLabel": remark_actions.LABELS["note"],
                "actorId": None,
                "actorName": answer["author"],
                "createdAt": answer["updatedAt"],
                "body": answer["text"],
                "parentId": None,
                "resolved": False,
            })
            continue
        items.append({
            "kind": "rating",
            # Тот же вид события, но другой источник: оценку участника и ответ
            # с улицы нельзя складывать в одно среднее, и в ленте они тоже
            # должны различаться на вид.
            "source": "survey",
            "id": answer["id"],
            "actions": ["rate"],
            "actionLabel": remark_actions.LABELS["rate"],
            # Респондента нет в `users`, и actorId ему взять неоткуда:
            # подписью служит `anonymous:<псевдоним>`.
            "actorId": None,
            "actorName": answer["author"],
            "createdAt": answer["updatedAt"],
            "scale": answer["question"],
            "value": answer["value"],
            "note": None,
        })

    for note in db.list_notes(docId, page_num_str, remarkId):
        items.append({
            "kind": "note",
            "source": "editor",
            "id": note["id"],
            "actions": ["note"],
            "actionLabel": remark_actions.LABELS["note"],
            "actorId": note["authorId"],
            "actorName": note["authorName"],
            "createdAt": note["createdAt"],
            "body": note["body"],
            "parentId": note["parentId"],
            "resolved": note["resolved"],
        })

    # Метки времени огрублены до дня (docs/anonymity-model.md), поэтому внутри
    # одного дня порядок задаёт id — он же порядок записи. id считается в
    # пределах своей таблицы, поэтому вид события входит в ключ; а с тех пор
    # как один вид приходит из двух таблиц (комментарий участника и открытый
    # ответ опроса — оба `note`), в ключ входит и источник.
    items.sort(key=lambda item: (item["createdAt"], item["kind"],
                                 item.get("source") or "", item["id"]),
               reverse=True)
    return {"items": items[:limit]}
