"""Публикация статики из git на том: кто каким файлом владеет.

Страницы читателя, оглавление книги и замечания пишет только API. Раньше их
писал ещё и content-sync, и отставший git возвращал читателю старые страницы
(2026-08-21). Здесь настоящий rsync, git не нужен: клон — просто каталог.
"""
import importlib.util
import shutil
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "content-sync" / "content_sync.py"
DOC = "medinsky11klass"

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="нужен rsync")


@pytest.fixture()
def cs(monkeypatch):
    spec = importlib.util.spec_from_file_location("content_sync", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # chown на uid 10001 доступен только root.
    mod.chowned = []
    monkeypatch.setattr(mod, "_chown_to_api", lambda paths: mod.chowned.extend(paths))
    return mod


def put(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def trees(tmp_path):
    repo, public = tmp_path / "repo", tmp_path / "public"
    for rel in ("index.html", "work/index.html", "survey/index.html", "js/page-view.js",
                f"{DOC}/metadata.json", f"{DOC}/index.html", f"{DOC}/pages/7/index.html",
                f"{DOC}/remarks/page_006.json", f"{DOC}/sections/1/index.html"):
        put(repo, rel, "из git")
    public.mkdir()
    return repo, public


def read(root, rel):
    return (root / rel).read_text(encoding="utf-8")


def test_stale_git_pages_never_replace_what_the_api_wrote(cs, trees):
    repo, public = trees
    owned = (f"{DOC}/index.html", f"{DOC}/pages/7/index.html", f"{DOC}/remarks/page_006.json")
    for rel in owned:
        put(public, rel, "от API")
    assert cs.publish(repo, public) is True
    for rel in owned:
        assert read(public, rel) == "от API"


def test_everything_else_comes_from_git(cs, trees):
    """`index.html` есть не только у книг: /work/ и /survey/ обязаны обновляться."""
    repo, public = trees
    rest = ("index.html", "work/index.html", "survey/index.html", "js/page-view.js",
            f"{DOC}/metadata.json", f"{DOC}/sections/1/index.html")
    for rel in rest:
        put(public, rel, "старое содержимое")
    put(public, "js/removed.js", "нет в git")
    cs.publish(repo, public)
    for rel in rest:
        assert read(public, rel) == "из git"
    assert not (public / "js/removed.js").exists()


def test_missing_pages_are_seeded_so_a_new_book_is_not_404(cs, trees):
    repo, public = trees
    cs.publish(repo, public)
    assert read(public, f"{DOC}/pages/7/index.html") == "из git"
    assert read(public, f"{DOC}/index.html") == "из git"
    # Замечания из git не берутся никогда: их канон — база.
    assert not (public / DOC / "remarks/page_006.json").exists()
    assert (public / DOC / "remarks").is_dir()


def test_api_gets_ownership_of_its_paths_only(cs, trees):
    repo, public = trees
    cs.publish(repo, public)
    assert sorted(p.relative_to(public).as_posix() for p in cs.chowned) == [
        f"{DOC}/index.html", f"{DOC}/pages", f"{DOC}/remarks"]
    assert not (public / "js/pages").exists()


@pytest.mark.parametrize("broken", ["index.html", f"{DOC}/metadata.json"])
def test_a_broken_clone_does_not_wipe_the_site(cs, trees, broken):
    """rsync --delete из пустого клона стёр бы сайт."""
    repo, public = trees
    put(public, "js/page-view.js", "живой сайт")
    (repo / broken).unlink()
    assert cs.publish(repo, public) is False
    assert read(public, "js/page-view.js") == "живой сайт"


def test_git_internals_and_old_service_files_stay_out(cs, trees):
    repo, public = trees
    put(repo, ".git/config", "x")
    put(repo, ".sync.lock", "")
    put(repo, ".last_fingerprint", "x")
    put(public, ".sync.lock", "")
    cs.publish(repo, public)
    assert not (public / ".git").exists()
    assert not (public / ".sync.lock").exists()
    assert not (public / ".last_fingerprint").exists()


def test_push_during_a_sync_triggers_one_more_sync(cs, monkeypatch):
    """Синхронизация, начатая до push, его уже не увидит: git fetch позади."""
    runs = []

    def sync():
        runs.append(1)
        if len(runs) == 1:
            cs.request_sync()  # push пришёл посреди работы
            cs.request_sync()  # и ещё один: оба покрывает один прогон
        return True

    monkeypatch.setattr(cs, "sync_once", sync)
    cs.request_sync()
    while cs.sync_requested.is_set():
        cs.run_next_sync()
    assert len(runs) == 2


def test_failed_sync_does_not_kill_the_worker(cs, monkeypatch):
    def boom():
        raise RuntimeError("нет сети")
    monkeypatch.setattr(cs, "sync_once", boom)
    cs.request_sync()
    cs.run_next_sync()


def test_api_is_asked_to_redraw_only_after_a_publication(cs, monkeypatch):
    asked = []
    monkeypatch.setattr(cs, "update_clone", lambda *a: None)
    monkeypatch.setattr(cs, "ask_api_to_republish", lambda: asked.append(1))
    monkeypatch.setattr(cs, "publish", lambda *a: False)
    cs.sync_once()
    assert asked == []
    monkeypatch.setattr(cs, "publish", lambda *a: True)
    cs.sync_once()
    assert asked == [1]
