"""Правка замечаний: создание, сохранение, узкие действия, архив, откат."""

import logging
import time
from uuid import uuid4
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

import annotation_categories
import db
import publisher
from web import access, validation

router = APIRouter()
logger = logging.getLogger("redpen.api")


def _check_optimistic_lock(body: Dict[str, Any], server_sha: str, docId: str, pageKey: str) -> Optional[Response]:
    """
    Compare the client's clientPageSha against the page's current
    serverPageSha (computed from the DB state). Returns a 409 Response if
    they conflict, else None. Missing clientPageSha is accepted
    (transitional) but logged.
    """
    client_sha = body.get("clientPageSha") if isinstance(body, dict) else None
    if not isinstance(client_sha, str) or not client_sha.strip():
        logger.warning("docId=%s pageKey=%s: clientPageSha missing (transitional)", docId, pageKey)
        return None

    if server_sha and client_sha != server_sha:
        logger.info("docId=%s pageKey=%s: optimistic lock conflict", docId, pageKey)
        return JSONResponse(status_code=409, content={"detail": "conflict", "serverPageSha": server_sha})
    return None


def _revision_conflict(exc: db.RevisionConflict, docId: str, pageKey: str,
                       remarkId: str) -> Response:
    logger.info("docId=%s pageKey=%s remarkId=%s: revision conflict", docId, pageKey, remarkId)
    return JSONResponse(status_code=409, content={
        "detail": "conflict", "serverPageSha": _current_page_sha(docId, pageKey),
        "revNo": exc.current})


def _current_page_sha(docId: str, page_num_str: str) -> str:
    return publisher.compute_page_sha(publisher.render_page(docId, page_num_str))


def _resolve_status(parsed: Dict[str, Any], existing: Optional[Dict[str, Any]]) -> str:
    """If the client sent an explicit status, use it. Otherwise preserve the
    existing remark's status (a PUT without status must not silently
    publish a draft); brand-new remarks default to published."""
    if "status" in parsed:
        return parsed["status"]
    if existing is not None:
        return existing["status"]
    return "published"


@router.get("/api/editor/{docId}/{pageNum}")
def get_editor_page(docId: str, pageNum: str, user: Optional[Dict[str, Any]] = Depends(access.get_optional_user)):
    """GET page data for editor, rendered from the SQLite remarks store.
    Anonymous/viewer callers see only published remarks; editor/admin
    additionally see drafts, flagged draft=true.

    Note the drafts are flagged with the boolean, NOT with a "draft" entry in
    "tags": the editor echoes the fields it received back in its PUT, and
    "draft" is a reserved tag name that would come back as a 400. The
    status->tag mirroring belongs to the static render only."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validation.validate_page_key(pageNum)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageNum")

    # Номера ревизий читаются раньше содержимого: проскочившая между ними правка
    # даст лишний 409, а не молча потерянный текст.
    rev_nos = db.page_rev_nos(docId, page_num_str)
    rendered = publisher.render_page(docId, page_num_str)
    # sha считается по «голому» render_page ДО обогащения: категория и теги в
    # него не входят и входить не должны (см. docstring render_page).
    sha = publisher.compute_page_sha(rendered)
    published_rows = db.list_page_remarks(docId, page_num_str)
    tags_by_id = {ann["remarkId"]: ann["tags"] for ann in published_rows}
    category_by_id = {ann["remarkId"]: ann["category"] for ann in published_rows}
    remarks = []
    for item in rendered:
        item = dict(item)
        item["revNo"] = rev_nos.get(item["id"], 0)
        if tags_by_id.get(item["id"]):
            item["tags"] = tags_by_id[item["id"]]
        item["category"] = annotation_categories.normalize_category(
            category_by_id.get(item["id"])
        )
        # render_page() заморожен в легаси-именах НАВСЕГДА: он вход
        # оптимистической блокировки, и сдвиг хеша выдал бы 409 всем открытым
        # сессиям редактора (см. его docstring). Наружу этот массив не отдаётся,
        # поэтому здесь, уже после подсчёта sha, вид переводится в текущее имя,
        # а прежнее из выдачи убирается.
        item["kind"] = db.LEGACY_KINDS.get(item.get("annType"), item.get("annType"))
        item.pop("annType", None)
        remarks.append(item)

    if user is not None and user.get("role") in access.EDITOR_ROLES:
        for ann in db.list_remarks(doc_id=docId, page_num=page_num_str, status="draft", limit=1000):
            item: Dict[str, Any] = {
                "id": ann["remarkId"], "text": ann["text"], "kind": ann["kind"],
                "draft": True, "revNo": rev_nos.get(ann["remarkId"], 0),
            }
            if ann["coordX"] is not None and ann["coordY"] is not None:
                item["coords"] = [ann["coordX"], ann["coordY"]]
            if ann["tags"]:
                item["tags"] = ann["tags"]
            item["category"] = annotation_categories.normalize_category(ann.get("category"))
            remarks.append(item)

    logger.info("GET editor docId=%s pageKey=%s remarks=%d", docId, page_num_str, len(remarks))
    return {
        "pageId": f"{docId}_page_{page_num_str}",
        "serverPageSha": sha,
        "remarks": remarks,
    }


async def _save_remark(docId: str, pageNum: str, remarkId: Optional[str],
                       request: Request, user: Dict[str, Any]) -> Any:
    """Общая часть POST и PUT: разобрать, проверить блокировки, записать,
    опубликовать. `remarkId=None` — id берётся из тела или выдаётся новый."""
    page_num_str = validation.page_target(docId, pageNum)
    body = await validation.json_body(request)
    ann = validation.parse_remark_body(body)
    base_rev_no = validation.base_rev_no(body)
    if remarkId is None:
        remarkId = ann.get("id") or f"srv-{int(time.time())}-{uuid4().hex[:6]}"

    conflict = _check_optimistic_lock(
        body, _current_page_sha(docId, page_num_str), docId, page_num_str)
    if conflict is not None:
        return conflict

    coord_x, coord_y = ann.get("coords") or (None, None)
    existing = db.get_remark(docId, page_num_str, remarkId)
    # Только для новых: строку с непривычным id, заведённую до проверки, она не
    # должна запирать от правки.
    if existing is None and not validation.validate_remark_id(remarkId):
        raise HTTPException(status_code=400, detail="invalid remarkId")
    status = _resolve_status(ann, existing)

    try:
        saved = db.upsert_remark_db(
            docId, page_num_str, remarkId, ann["kind"], ann["text"],
            coord_x=coord_x, coord_y=coord_y, status=status, author_id=user["userId"],
            action="update" if existing else "create",
            # None у тегов и категории — «ключа не было, не трогать»: сохранение
            # текста не должно их сбрасывать. Пустой список тегов их очищает.
            tags=ann.get("tags"),
            category=ann.get("category"),
            summary=ann.get("summary"),
            base_rev_no=base_rev_no,
        )
    except db.RevisionConflict as exc:
        return _revision_conflict(exc, docId, page_num_str, remarkId)
    write_ok, new_sha = await run_in_threadpool(_publish_and_sha, docId, page_num_str)
    published = write_ok and status == "published"

    logger.info(
        "%s editor SUCCESS docId=%s pageKey=%s remarkId=%s status=%s published=%s",
        request.method, docId, page_num_str, remarkId, status, published,
    )
    return {"id": remarkId, "serverPageSha": new_sha, "published": published,
            "revNo": saved["revNo"]}


@router.post("/api/editor/{docId}/{pageNum}")
async def post_editor_remark(docId: str, pageNum: str, request: Request, user: Dict[str, Any] = Depends(access.require_editor)):
    """POST new remark: upserts into the DB, records history, republishes."""
    return await _save_remark(docId, pageNum, None, request, user)


@router.put("/api/editor/{docId}/{pageNum}/{remarkId}")
async def put_editor_remark(docId: str, pageNum: str, remarkId: str, request: Request, user: Dict[str, Any] = Depends(access.require_editor)):
    """PUT update (or create, if remarkId doesn't exist yet) an remark."""
    return await _save_remark(docId, pageNum, remarkId, request, user)


@router.delete("/api/editor/{docId}/{pageNum}/{remarkId}")
def delete_editor_remark(docId: str, pageNum: str, remarkId: str, user: Dict[str, Any] = Depends(access.require_editor)):
    """Убрать замечание в архив и перепубликовать страницу.

    Обратимо: вернуть из архива можно PATCH .../status. Стереть навсегда —
    отдельный маршрут .../purge (только админ)."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validation.validate_page_key(pageNum)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageNum")

    archived = db.archive_remark(docId, page_num_str, remarkId,
                                 author_id=user["userId"])
    if not archived:
        raise HTTPException(status_code=404, detail="remark not found")

    published = publisher.publish_page(docId, page_num_str)
    new_sha = _current_page_sha(docId, page_num_str)

    logger.info(
        "ARCHIVE editor SUCCESS docId=%s pageKey=%s remarkId=%s published=%s",
        docId, page_num_str, remarkId, published,
    )
    return {"id": remarkId, "serverPageSha": new_sha, "published": published}


@router.delete("/api/editor/{docId}/{pageNum}/{remarkId}/purge")
def purge_editor_remark(docId: str, pageNum: str, remarkId: str,
                              user: Dict[str, Any] = Depends(access.require_admin_csrf)):
    """Стереть замечание навсегда: строку, все связанные данные и историю.

    Только админ. Необратимо. В журнале остаётся ровно одна запись
    (`action='purge'`: кто и когда). Применимо при любом статусе — и к
    архивному, и к живому замечанию; во втором случае страница ещё несёт
    замечание, поэтому перепубликуем её."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validation.validate_page_key(pageNum)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageNum")

    purged = db.purge_remark(docId, page_num_str, remarkId,
                             author_id=user["userId"])
    if not purged:
        raise HTTPException(status_code=404, detail="remark not found")

    published = publisher.publish_page(docId, page_num_str)
    new_sha = _current_page_sha(docId, page_num_str)

    logger.info(
        "PURGE editor SUCCESS docId=%s pageKey=%s remarkId=%s by=%s published=%s",
        docId, page_num_str, remarkId, user["userId"], published,
    )
    return {"id": remarkId, "serverPageSha": new_sha, "published": published}


def _publish_and_sha(doc_id: str, page_num_str: str):
    """Записать страницу в статику и посчитать её хеш.

    Обе половины — работа с диском: publish_page разбирает metadata.json,
    перечитывает JSON страницы, перерисовывает HTML и делает две записи с
    fsync, а хеш считается по ещё одному рендеру. Из обработчиков, которые
    читают тело запроса (то есть остаются `async`), вызывается через
    run_in_threadpool: API работает одним воркером, и эта работа на цикле
    событий останавливала весь сервис."""
    published = publisher.publish_page(doc_id, page_num_str)
    return published, _current_page_sha(doc_id, page_num_str)


async def _patch_result(docId: str, page_num_str: str, remarkId: str,
                        ann: Dict[str, Any], operation: str) -> Dict[str, Any]:
    published, new_sha = await run_in_threadpool(
        _publish_and_sha, docId, page_num_str)
    logger.info(
        "PATCH %s SUCCESS docId=%s pageKey=%s remarkId=%s status=%s published=%s",
        operation, docId, page_num_str, remarkId, ann["status"], published,
    )
    return {"id": remarkId, "remark": ann, "serverPageSha": new_sha,
            "published": published}


@router.patch("/api/editor/{docId}/{pageNum}/{remarkId}/status")
async def patch_remark_status(docId: str, pageNum: str, remarkId: str, request: Request,
                              user: Dict[str, Any] = Depends(access.require_editor)):
    """Опубликовать черновик, вернуть замечание в черновики, отклонить его или
    достать из архива (status='draft'/'published'/'rejected').

    Отклонение — вердикт по содержанию («читателю это не годится»), а не
    уборка: замечание остаётся в базе со всей историей, со страницы читателя
    уходит (в статику попадают только опубликованные и черновики), из рабочих
    списков по умолчанию скрыто. Вернуть — этим же PATCH со status='draft'.
    Причину отклонения пишут в `summary`: она ложится в ревизию.

    'archived' сюда не принимается: архивация — отдельная операция с собственным
    маршрутом (DELETE), и смешивать их значило бы прятать её за словом «статус».
    Обратный переход (из архива в работу) идёт как раз этим PATCH — diff
    подпишет его 'restore'."""
    page_num_str = validation.page_target(docId, pageNum)
    body = await validation.json_body(request)
    status = body.get("status")
    if status not in validation.EDITABLE_STATUSES:
        raise HTTPException(status_code=400,
                            detail="status must be 'draft', 'published' or 'rejected'")

    ann = db.set_status_db(docId, page_num_str, remarkId, status,
                           author_id=user["userId"], summary=validation.edit_summary(body))
    if ann is None:
        raise HTTPException(status_code=404, detail="remark not found")
    return await _patch_result(docId, page_num_str, remarkId, ann, "status")


@router.patch("/api/editor/{docId}/{pageNum}/{remarkId}/category")
async def patch_remark_category(docId: str, pageNum: str, remarkId: str, request: Request,
                                user: Dict[str, Any] = Depends(access.require_editor)):
    """Сменить категорию. null сбрасывает в «Прочее».

    В отличие от PUT, здесь отсутствие ключа не значит «не трогать»: смена
    категории — единственное, зачем этот маршрут зовут."""
    page_num_str = validation.page_target(docId, pageNum)
    body = await validation.json_body(request)
    if "category" not in body:
        raise HTTPException(status_code=400, detail="category is required")
    try:
        category = annotation_categories.normalize_category(body["category"])
    except annotation_categories.CategoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    ann = db.set_category_db(docId, page_num_str, remarkId, category,
                             author_id=user["userId"], summary=validation.edit_summary(body))
    if ann is None:
        raise HTTPException(status_code=404, detail="remark not found")
    return await _patch_result(docId, page_num_str, remarkId, ann, "category")


@router.patch("/api/editor/{docId}/{pageNum}/{remarkId}/tags")
async def patch_remark_tags(docId: str, pageNum: str, remarkId: str, request: Request,
                            user: Dict[str, Any] = Depends(access.require_editor)):
    """Заменить набор тегов целиком. Пустой список очищает теги."""
    page_num_str = validation.page_target(docId, pageNum)
    body = await validation.json_body(request)
    if "tags" not in body:
        raise HTTPException(status_code=400, detail="tags is required")
    try:
        tags = db.normalize_tags(body["tags"])
    except db.TagError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    ann = db.set_tags_db(docId, page_num_str, remarkId, tags,
                         author_id=user["userId"], summary=validation.edit_summary(body))
    if ann is None:
        raise HTTPException(status_code=404, detail="remark not found")
    return await _patch_result(docId, page_num_str, remarkId, ann, "tags")


@router.post("/api/history/{histId}/revert")
def revert_history(histId: int, user: Dict[str, Any] = Depends(access.require_editor)):
    """Restore a remark to the exact state recorded in a history
    snapshot (including that snapshot's own status -- reverting to an
    archive-record re-archives, which is intentional: the cabinet shows every
    record's action and lets the user pick the state they want back).

    This is not the ordinary way out of the archive -- that is PATCH
    .../status. Revert only matters when you want an older snapshot back."""
    record = db.get_history_record(histId)
    if record is None:
        raise HTTPException(status_code=404, detail="history record not found")
    if record["action"] == "purge":
        raise HTTPException(status_code=409, detail="purged remark cannot be restored")

    snapshot = record["snapshot"] or {}
    doc_id = record["docId"]
    page_num = record["pageNum"]
    remark_id = record["remarkId"]
    coords = None
    if snapshot.get("coordX") is not None and snapshot.get("coordY") is not None:
        coords = [snapshot["coordX"], snapshot["coordY"]]

    # Откат возвращает и то, кем была назначена категория: иначе догадка агента
    # становилась «решением человека» и выпадала из очереди неразобранных. Снимки
    # старше колонки category_source источника не несут — для них честнее
    # «требует проверки», чем выдуманное решение.
    category = snapshot.get("category")
    category_source = None
    if category is not None:
        category_source = snapshot.get("categorySource") or (
            db.DEFAULT_CATEGORY_SOURCE
            if category == annotation_categories.DEFAULT_CATEGORY else "tags-backfill")

    db.upsert_remark_db(
        doc_id, page_num, remark_id, snapshot.get("kind"), snapshot.get("text"),
        coord_x=coords[0] if coords else None, coord_y=coords[1] if coords else None,
        status=snapshot.get("status", "published"), author_id=user["userId"], action="revert",
        # Only snapshots taken after tags existed carry the key; older ones must
        # leave the current tag set alone rather than clear it.
        tags=snapshot["tags"] if "tags" in snapshot else None,
        category=category,
        category_source=category_source,
        category_set_by=snapshot.get("categorySetBy"),
    )
    published = publisher.publish_page(doc_id, page_num)
    new_sha = _current_page_sha(doc_id, page_num)

    logger.info(
        "revert histId=%s docId=%s pageKey=%s remarkId=%s by=%s",
        histId, doc_id, page_num, remark_id, user["userId"],
    )
    return {"remarkId": remark_id, "docId": doc_id, "pageNum": page_num, "serverPageSha": new_sha, "published": published}
