"""Статус «отклонено» (`rejected`).

Отклонение — вердикт по содержанию («читателю это не годится»), а не уборка.
Ставится обычным PATCH .../status (и PUT), обратимо тем же PATCH. Отклонённое
замечание:
- не попадает в статику — ни как опубликованное, ни как черновик;
- скрыто из рабочих списков, пока его не спросят явно (`status=rejected` или
  `includeRejected=true`);
- не раздаётся в опросе, хотя из пула не вычёркивается;
- считается отдельной цифрой в сводке по параграфам и в статистике.
"""

import os

import pytest

pytest.importorskip("fastapi")

import config  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402,F401
import publisher  # noqa: E402
import remark_actions  # noqa: E402
from _auth_helpers import login  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(config, "BOOTSTRAP_INVITE_CODE", "")
    monkeypatch.setattr(config, "DB_PATH", os.path.join(tmp_path, "redpen.db"))
    monkeypatch.setattr(config, "PUBLISH_DIR", str(tmp_path / "public"))
    if db._conn is not None:
        db._conn.close()
    db._conn = None
    db.init_db()
    yield
    if db._conn is not None:
        db._conn.close()
    db._conn = None


DOC = "rejectdoc"
PAGE = "42"
PAGE_KEY = "042"


def _editor(monkeypatch, sub="rej-editor"):
    return login(monkeypatch, sub, role="editor")


def _create(client, remark_id="r-1", status="draft", text="черновик агента"):
    r = client.post(f"/api/editor/{DOC}/{PAGE}",
                    json={"id": remark_id, "kind": "minor", "text": text,
                          "coords": [10, 20], "status": status})
    assert r.status_code == 200, r.text
    return remark_id


def _reject(client, remark_id="r-1", summary="отклонено: факт не подтвердился"):
    r = client.patch(f"/api/editor/{DOC}/{PAGE}/{remark_id}/status",
                     json={"status": "rejected", "summary": summary})
    assert r.status_code == 200, r.text
    return r


def _static_ids():
    return [a["id"] for a in publisher.render_page_static(DOC, PAGE_KEY)]


def _last(remark_id="r-1"):
    return db.list_history(doc_id=DOC, remark_id=remark_id, limit=1)[0]


# --- переход и журнал ------------------------------------------------------


def test_reject_draft_writes_reject_revision_with_reason(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor)
    _reject(editor)

    assert db.get_remark(DOC, PAGE_KEY, "r-1")["status"] == "rejected"
    last = _last()
    assert last["changes"] == ["reject"]
    assert last["summary"] == "отклонено: факт не подтвердился"


def test_unreject_back_to_draft(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor)
    _reject(editor)

    r = editor.patch(f"/api/editor/{DOC}/{PAGE}/r-1/status", json={"status": "draft"})
    assert r.status_code == 200, r.text
    assert db.get_remark(DOC, PAGE_KEY, "r-1")["status"] == "draft"
    assert _last()["changes"] == ["unreject"]


def test_published_can_be_rejected_too(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor, status="published")
    _reject(editor)
    assert _last()["changes"] == ["reject"]


def test_put_accepts_rejected_status(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor)
    r = editor.put(f"/api/editor/{DOC}/{PAGE}/r-1",
                   json={"kind": "minor", "text": "черновик агента",
                         "coords": [10, 20], "status": "rejected"})
    assert r.status_code == 200, r.text
    assert db.get_remark(DOC, PAGE_KEY, "r-1")["status"] == "rejected"


def test_archived_still_refused_by_patch_status(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor)
    r = editor.patch(f"/api/editor/{DOC}/{PAGE}/r-1/status", json={"status": "archived"})
    assert r.status_code == 400


def test_rejected_can_be_archived_and_restored(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor)
    _reject(editor)
    assert editor.delete(f"/api/editor/{DOC}/{PAGE}/r-1").status_code == 200
    assert _last()["changes"] == ["archive"]


def test_labels():
    assert remark_actions.label(["reject"]) == "отклонено"
    assert remark_actions.label(["unreject"]) == "отмена отклонения"
    assert remark_actions.diff_snapshots({"status": "rejected"},
                                         {"status": "published"}) == ["unreject"]
    assert remark_actions.diff_snapshots({"status": "archived"},
                                         {"status": "rejected"}) == ["reject"]


def test_rejected_is_a_reserved_tag():
    with pytest.raises(db.TagError):
        db.normalize_tags(["rejected"])


# --- показ -----------------------------------------------------------------


def test_rejected_never_reaches_static(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor, remark_id="r-draft")
    _create(editor, remark_id="r-pub", status="published")
    assert set(_static_ids()) == {"r-draft", "r-pub"}

    _reject(editor, "r-draft")
    _reject(editor, "r-pub")
    assert _static_ids() == []


def test_reject_does_not_shift_page_sha(monkeypatch):
    """Отклонение черновика не трогает `compute_page_sha` (там только
    опубликованные) — открытые сессии редактора не получат 409."""
    editor = _editor(monkeypatch)
    _create(editor, remark_id="r-pub", status="published")
    _create(editor, remark_id="r-draft")
    before = publisher.compute_page_sha(publisher.render_page(DOC, PAGE_KEY))
    _reject(editor, "r-draft")
    after = publisher.compute_page_sha(publisher.render_page(DOC, PAGE_KEY))
    assert before == after


def test_list_hides_rejected_unless_asked(monkeypatch):
    editor = _editor(monkeypatch)
    _create(editor, remark_id="r-live")
    _create(editor, remark_id="r-rej")
    _create(editor, remark_id="r-arch")
    _reject(editor, "r-rej")
    editor.delete(f"/api/editor/{DOC}/{PAGE}/r-arch")

    def ids(**params):
        data = editor.get("/api/remarks", params={"docId": DOC, **params}).json()
        assert data["total"] == len(data["items"])
        return {i["remarkId"] for i in data["items"]}

    assert ids() == {"r-live"}
    assert ids(status="rejected") == {"r-rej"}
    assert ids(includeRejected="true") == {"r-live", "r-rej"}
    assert ids(includeArchived="true") == {"r-live", "r-arch"}
    assert ids(includeRejected="true", includeArchived="true") == {"r-live", "r-rej", "r-arch"}


def test_counts_and_stats(monkeypatch):
    editor = _editor(monkeypatch)
    db.replace_sections(DOC, [{"sectionId": "1", "title": "§ 1",
                               "pageStart": 40, "pageEnd": 45}])
    _create(editor, remark_id="r-live")
    _create(editor, remark_id="r-rej")
    _reject(editor, "r-rej")

    counts = db.list_sections(DOC)[0]["counts"]
    assert counts["total"] == 1
    assert counts["draft"] == 1
    assert counts["rejected"] == 1
    assert counts["unclassified"] == 1

    stats = {d["docId"]: d for d in db.get_stats()["docs"]}[DOC]
    assert stats["rejected"] == 1
    assert stats["draft"] == 1


def test_pool_pick_skips_rejected_and_archived(monkeypatch):
    editor = _editor(monkeypatch)
    for rid in ("r-live", "r-rej", "r-arch"):
        _create(editor, remark_id=rid)
        db.pool_add(DOC, PAGE_KEY, rid)
    _reject(editor, "r-rej")
    editor.delete(f"/api/editor/{DOC}/{PAGE}/r-arch")

    picked = db.pool_pick(respondent_id=999_999, limit=10)
    assert [i["remarkId"] for i in picked["items"]] == ["r-live"]
    assert picked["remaining"] == 1
    # Из пула не вычеркнуто: вернут из отклонённых — снова пойдёт в раздачу.
    assert db.pool_contains(DOC, PAGE_KEY, "r-rej")
