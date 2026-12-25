"""Полная перепубликация: все страницы манифеста и запрос от content-sync."""
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import config  # noqa: E402
import main  # noqa: E402
import publisher  # noqa: E402
from test_publish_reaches_reader import DOC, MANIFEST, _inline_data, _page_html, site  # noqa: E402,F401
import db  # noqa: E402

_SRC = Path(__file__).resolve().parents[1] / "content-sync" / "content_sync.py"


def _content_sync():
    spec = importlib.util.spec_from_file_location("content_sync", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pages_without_remarks_are_drawn_too(site):
    """Их пишет только API: в 10 классе без этого не было бы ни одной страницы."""
    publisher.publish_all()
    for label in ("6", "7", "8"):
        assert _inline_data(_page_html(site, label)) == []
    assert (Path(site) / "index.html").exists()


def test_stale_page_on_the_volume_is_corrected(site):
    db.upsert_remark_db(DOC, "006", "a1", "major", "свежий текст", coord_x=1, coord_y=1,
                        action="create")
    for label in ("6", "7"):
        page = Path(site) / "pages" / label / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text("старая страница", encoding="utf-8")
    publisher.publish_all()
    assert "свежий текст" in _page_html(site, "6")
    assert "старая страница" not in _page_html(site, "7")


def test_page_that_left_the_manifest_is_removed(site):
    gone = Path(site) / "pages" / "999" / "index.html"
    gone.parent.mkdir(parents=True)
    gone.write_text("прежняя нумерация", encoding="utf-8")
    publisher.publish_all()
    assert not gone.parent.exists()
    assert _page_html(site, "7")


def test_empty_manifest_removes_nothing(site):
    publisher.publish_all()
    (Path(site) / "metadata.json").write_text(json.dumps({**MANIFEST, "pages": []}),
                                              encoding="utf-8")
    publisher.publish_all()
    assert _page_html(site, "7")


def test_request_during_a_run_gives_one_more_run(monkeypatch):
    started, release, runs = threading.Event(), threading.Event(), []

    def fake():
        runs.append(1)
        started.set()
        assert release.wait(5)
        return {"pages": 0, "failed": 0}

    monkeypatch.setattr(publisher, "publish_all", fake)
    thread = publisher.request_publish_all("первый")
    assert started.wait(5)
    publisher.request_publish_all("второй")
    publisher.request_publish_all("третий")
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert len(runs) == 2


@pytest.fixture
def asked(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "секрет")
    monkeypatch.setattr(publisher, "request_publish_all", calls.append)
    return calls


def _post(timestamp, signature):
    return TestClient(main.app).post("/api/internal/republish", headers={
        "X-Sync-Timestamp": timestamp, "X-Sync-Signature": signature})


def test_signature_made_by_content_sync_is_accepted(asked):
    now = str(int(time.time()))
    assert _post(now, _content_sync().republish_signature("секрет", now)).status_code == 202
    assert asked == ["content-sync"]


@pytest.mark.parametrize("case", ["чужой секрет", "старая метка", "не число", "пусто"])
def test_bad_signature_is_refused(asked, case):
    sign = _content_sync().republish_signature
    now = str(int(time.time()))
    old = str(int(time.time()) - 3600)
    timestamp, signature = {
        "чужой секрет": (now, sign("другой", now)),
        "старая метка": (old, sign("секрет", old)),
        "не число": ("abc", sign("секрет", "abc")),
        "пусто": ("", ""),
    }[case]
    assert _post(timestamp, signature).status_code == 401
    assert asked == []


def test_without_a_secret_the_route_is_off(asked, monkeypatch):
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "")
    now = str(int(time.time()))
    assert _post(now, _content_sync().republish_signature("", now)).status_code == 503
    assert asked == []
