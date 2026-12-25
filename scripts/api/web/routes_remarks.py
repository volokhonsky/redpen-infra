"""Чтение замечаний и сопутствующих списков для рабочего места."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

import annotation_categories
import db
import remark_actions
from web import access, validation

router = APIRouter()


@router.get("/api/remarks")
def list_remarks(
    docId: Optional[str] = None,
    pageKey: Optional[str] = None,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    authorId: Optional[int] = None,
    q: Optional[str] = None,
    tag: Optional[str] = None,
    category: Optional[str] = None,
    categorySource: Optional[str] = None,
    section: Optional[str] = None,
    inPool: Optional[bool] = None,
    includeArchived: bool = False,
    includeRejected: bool = False,
    limit: int = 50,
    offset: int = 0,
    user: Dict[str, Any] = Depends(access.require_editor_read),
):
    validated = validation.validate_list_params(docId, pageKey, kind,
                                      status, limit, offset, q)
    if tag is not None:
        try:
            tag = db.normalize_tag(tag)
        except db.TagError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    # Категория и её источник — вход очереди приёмки: «показать неразобранное»
    # это categorySource=default, «проверить решения агента» — categorySource=agent.
    if category is not None:
        try:
            category = annotation_categories.normalize_category(category)
        except annotation_categories.CategoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if categorySource is not None:
        try:
            categorySource = db.normalize_category_source(categorySource)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    kind = validated["kind"]
    # inPool — членство в пуле опроса. Признак приходит в каждой строке, а не
    # только в фильтре: без него кнопка «в опрос» работала в один конец —
    # положить можно было, а увидеть, что замечание уже там, нельзя.
    items = db.list_remarks(
        doc_id=docId, page_num=validated["pageKey"], kind=kind, status=status,
        author_id=authorId, q=q, limit=limit, offset=offset, tag=tag,
        category=category, category_source=categorySource, section_id=section,
        in_pool=inPool, with_pool=True, include_archived=includeArchived,
        include_rejected=includeRejected,
    )
    total = db.count_remarks(
        doc_id=docId, page_num=validated["pageKey"], kind=kind, status=status,
        author_id=authorId, q=q, tag=tag,
        category=category, category_source=categorySource, section_id=section,
        in_pool=inPool, include_archived=includeArchived,
        include_rejected=includeRejected,
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/api/remarks/{docId}/{pageKey}/{remarkId}")
def get_one_remark(docId: str, pageKey: str, remarkId: str,
                             user: Dict[str, Any] = Depends(access.require_editor_read)):
    """Одно замечание целиком — вход карточки в редакторе.

    Список `/api/remarks` для этого не годится: карточке нужен конкретный
    замечание по адресу, а не страница выдачи, из которой его надо выуживать."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validation.validate_page_key(pageKey)
    rev_no = db.head_rev_no(docId, page_num_str, remarkId)  # раньше содержимого
    ann = db.get_remark(docId, page_num_str, remarkId, with_pool=True)
    if ann is None:
        raise HTTPException(status_code=404, detail="remark not found")
    section = db.find_section_for_page(docId, page_num_str)
    return {"remark": ann, "section": section, "revNo": rev_no}


@router.get("/api/sections")
def get_sections(docId: str, user: Dict[str, Any] = Depends(access.require_editor_read)):
    """Параграфы документа со сводкой — доска работ редактора.

    Сводка включает число черновиков и неразобранных по категориям, поэтому
    эндпоинт редакторский, хотя сама разметка параграфов публична (она приезжает
    из manifest metadata.json через scripts/api/import_sections.py)."""
    if not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    return {"sections": db.list_sections(docId)}


@router.get("/api/tags")
def get_tags(docId: Optional[str] = None, user: Dict[str, Any] = Depends(access.require_editor_read)):
    """Tag vocabulary in use, with counts -- populates the cabinet's filter."""
    if docId is not None and not validation.validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    return {"tags": db.list_all_tags(docId)}


@router.get("/api/history")
def list_history(
    docId: Optional[str] = None,
    pageKey: Optional[str] = None,
    remarkId: Optional[str] = None,
    authorId: Optional[int] = None,
    action: Optional[str] = None,
    # Состав изменения: `action` отвечает, кто и чем записал ревизию, `changed`
    # — что при этом изменилось. Разные вопросы, разные фильтры.
    changed: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    user: Dict[str, Any] = Depends(access.require_editor_read),
):
    validated = validation.validate_list_params(docId, pageKey, None, None, limit, offset, None)
    if changed is not None and not remark_actions.is_known(changed):
        raise HTTPException(
            status_code=400,
            detail=f"changed must be one of: {', '.join(remark_actions.ACTIONS)}")
    items = db.list_history(
        doc_id=docId, page_num=validated["pageKey"], remark_id=remarkId,
        author_id=authorId,
        action=action, changed=changed, limit=limit, offset=offset,
    )
    return {"items": items, "hasMore": len(items) == limit, "limit": limit, "offset": offset}


@router.get("/api/stats")
def get_stats(user: Dict[str, Any] = Depends(access.require_user)):
    return db.get_stats()
