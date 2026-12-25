"""Разбор и проверка того, что прислал клиент."""

import re
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request

import annotation_categories
import db


MAX_SUMMARY_LENGTH = 200

#: Предел на длину текста замечания. Пределы есть у резюме правки (200), у
#: тегов (64), у рабочего комментария (4000) и у открытого ответа опроса
#: (1000) — у самого текста замечания не было. Каждая правка копирует его
#: целиком в remark_history и перерисовывает им страницу статики, так что цену
#: длинного текста платят и база, и диск, и все последующие ревизии. Самое
#: длинное замечание в корпусе — около четырёх тысяч символов.
MAX_REMARK_TEXT_LENGTH = 20000

#: Предел на длину идентификаторов, приходящих из адреса. `docId` проверялся
#: регулярным выражением без предела длины, `remarkId` не проверялся вовсе,
#: хотя служит ключом в пяти таблицах.
MAX_ID_LENGTH = 128
REMARK_STATUSES = ("published", "draft", "rejected", "archived")
#: Статусы, которые ставятся обычной правкой (PUT и PATCH .../status).
#: 'archived' в их число не входит: у архивации свой маршрут (DELETE).
EDITABLE_STATUSES = ("draft", "published", "rejected")
# "general" ушёл: см. docs/general-migration-map.json. Строки со status='archived'
# могут по-прежнему иметь kind='general' — их никто не читает, кроме истории.
REMARK_KINDS = ("major", "minor")


def parse_remark_body(body: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    remark_kind = body.get("kind")
    text = body.get("text")
    coords = body.get("coords", None)

    if not isinstance(remark_kind, str) or remark_kind.strip() == "":
        raise HTTPException(status_code=400, detail="kind must be a string")
    # "general" (общее замечание к странице) is retired: it had no anchor on
    # the scan, and with per-page addresses every comment needs one. Rejected
    # rather than silently accepted so old clients fail loudly.
    if remark_kind not in REMARK_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {', '.join(REMARK_KINDS)}")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text must be a string")
    if len(text) > MAX_REMARK_TEXT_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"text must be at most {MAX_REMARK_TEXT_LENGTH} characters")

    ann: Dict[str, Any] = {"kind": remark_kind, "text": text}

    if coords is not None:
        if (
                isinstance(coords, list)
                and len(coords) >= 2
                and isinstance(coords[0], int)
                and isinstance(coords[1], int)
        ):
            ann["coords"] = [coords[0], coords[1]]
        else:
            raise HTTPException(status_code=400, detail="coords must be [x,y] integers")

    if "id" in body and isinstance(body["id"], str) and body["id"].strip() != "":
        remark_id = body["id"].strip()
        if not validate_remark_id(remark_id):
            raise HTTPException(status_code=400, detail="invalid id")
        ann["id"] = remark_id

    if "status" in body:
        status = body["status"]
        if status not in EDITABLE_STATUSES:
            raise HTTPException(status_code=400,
                                detail="status must be 'draft', 'published' or 'rejected'")
        ann["status"] = status

    # Absent "tags" means "leave them alone" (see routes_editor._save_remark); [] clears them.
    if "tags" in body:
        try:
            ann["tags"] = db.normalize_tags(body["tags"])
        except db.TagError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # Категория — ровно одна на замечание, отдельным полем. Отсутствие ключа =
    # «не трогать» (там же), null = сбросить в 'other'.
    if "category" in body:
        try:
            ann["category"] = annotation_categories.normalize_category(body["category"])
        except annotation_categories.CategoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # Резюме правки — как в Википедии: одна строка «что и зачем изменено»,
    # видимая в истории замечания и в ленте изменений. Необязательное:
    # заставлять писать его на каждое движение маркера не за что.
    if "summary" in body and body["summary"] is not None:
        summary = str(body["summary"]).strip()
        if len(summary) > MAX_SUMMARY_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"summary must be at most {MAX_SUMMARY_LENGTH} characters")
        ann["summary"] = summary or None

    return ann


def base_rev_no(body: Any) -> Optional[int]:
    """`baseRevNo` — номер ревизии замечания, которую клиент видел.

    Второй ключ блокировки рядом с clientPageSha. Хеш страницы считается только
    по опубликованным замечаниям, поэтому двух одновременных правок черновика он
    не замечал. Отсутствие ключа допустимо: старые вкладки его не присылают."""
    value = body.get("baseRevNo") if isinstance(body, dict) else None
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(status_code=400, detail="baseRevNo must be a non-negative integer")
    return value


def validate_doc_id(doc_id: str) -> bool:
    """Validate docId: alphanumeric, underscore, hyphen"""
    if not doc_id or len(doc_id) > MAX_ID_LENGTH:
        return False
    return bool(re.fullmatch(r"[a-z0-9_-]+", doc_id))


def validate_remark_id(remark_id: str) -> bool:
    """Идентификатор замечания приходит из адреса и становится ключом строки в
    remarks, remark_tags, remark_history, rating_pool и survey_answers.
    Проверки на него не было вовсе."""
    if not remark_id or len(remark_id) > MAX_ID_LENGTH:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_.:-]+", remark_id))


def validate_page_key(key: str) -> Optional[str]:
    """
    Validate and normalize a page file key (docs/page-addressing-proposal.md
    B.4): accepts ^-?\\d{1,3}$ -- "6", "006", "000", "-1", "-01" -- and
    returns the normalized key matching the page_<key>.json filename:
    non-negative -> zfill(3) ("6"/"006" -> "006"); negative -> "-" +
    zfill(2) of the absolute value ("-1"/"-01" -> "-01"). Invalid input
    (wrong shape, out of range) -> None, caller responds 400.
    """
    if not isinstance(key, str) or not re.fullmatch(r"-?\d{1,3}", key):
        return None
    n = int(key)
    return f"-{abs(n):02d}" if n < 0 else f"{n:03d}"


#
# Публикация черновика, смена категории и правка тегов ездили в общем PUT
# вместе с текстом: чтобы опубликовать замечание, очередь приёмки была обязана
# прислать его целиком. Отдельные операции делают действие явным — и в журнале
# (состав изменения выходит ровно один), и в логе, и в UI.
#
# serverPageSha эти операции не требуют. Оптимистическая блокировка защищает от
# того, что двое одновременно правят один текст; статус, категория и теги в этом
# смысле не конфликтуют. Публикация черновика при этом sha страницы всё же
# сдвигает — черновики не входят в render_page() — и открытая сессия редактора
# получит 409 на следующем сохранении. Это правильно: страница действительно
# изменилась.

def page_target(docId: str, pageNum: str) -> str:
    if not validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validate_page_key(pageNum)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageNum")
    return page_num_str


async def json_body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return body if isinstance(body, dict) else {}


def edit_summary(body: Dict[str, Any]) -> Optional[str]:
    if "summary" not in body or body["summary"] is None:
        return None
    summary = str(body["summary"]).strip()
    if len(summary) > MAX_SUMMARY_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"summary must be at most {MAX_SUMMARY_LENGTH} characters")
    return summary or None


def validate_list_params(
    docId: Optional[str], pageKey: Optional[str], kind: Optional[str],
    status: Optional[str], limit: int, offset: int, q: Optional[str],
) -> Dict[str, Any]:
    if docId is not None and not validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = None
    if pageKey is not None:
        page_num_str = validate_page_key(pageKey)
        if page_num_str is None:
            raise HTTPException(status_code=400, detail="invalid pageKey")
    if status is not None and status not in REMARK_STATUSES:
        raise HTTPException(status_code=400, detail="invalid status")
    if kind is not None:
        if kind not in REMARK_KINDS:
            raise HTTPException(status_code=400, detail="invalid kind")
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 200")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be >= 0")
    if q is not None and len(q) > 200:
        raise HTTPException(status_code=400, detail="q must be at most 200 characters")
    return {"pageKey": page_num_str, "kind": kind}


#
# Рабочие данные редактора. Ни один маршрут ниже не вызывает publish_page:
# оценки и комментарии в статику не попадают — это не «пока не сделано», а
# условие задачи (главный инвариант проекта, docs/README.md).


def remark_target(docId: str, pageKey: str, remarkId: str) -> str:
    """Проверить адрес и убедиться, что замечание существует. Возвращает
    нормализованный ключ страницы."""
    if not validate_doc_id(docId):
        raise HTTPException(status_code=400, detail="invalid docId")
    page_num_str = validate_page_key(pageKey)
    if page_num_str is None:
        raise HTTPException(status_code=400, detail="invalid pageKey")
    if not validate_remark_id(remarkId):
        raise HTTPException(status_code=400, detail="invalid remarkId")
    if db.get_remark(docId, page_num_str, remarkId) is None:
        raise HTTPException(status_code=404, detail="remark not found")
    return page_num_str
