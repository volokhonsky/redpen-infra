#!/usr/bin/env python3
"""Публикация статики: git-клон redpen-publish → том, который раздаёт nginx.

Запускается при старте контейнера и по вебхуку GitHub на каждый push.

У каждого файла на томе один владелец. Страницы читателя (`<doc>/pages/`),
оглавление книги (`<doc>/index.html`) и замечания (`<doc>/remarks/`) пишет API
из базы, всё остальное — этот скрипт из git. Раньше страницы писали оба, и
отставший git возвращал читателю старое (2026-08-21). После выкладки скрипт
просит API перерисовать страницы: в git могли измениться манифест, заголовки
или список параграфов.
"""
import hashlib
import hmac
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable, List
from urllib.parse import urlparse

REPO_DIR = Path(os.environ.get("REPO_DIR", "/srv/repo"))
PUBLIC_DIR = Path(os.environ.get("PUBLIC_DIR", "/srv/public"))

#: Под этим uid работает контейнер API. Этот процесс работает от root.
API_UID = 10001


def log(*args) -> None:
    print("[content-sync]", *args, file=sys.stderr, flush=True)


def run(cmd: List[str], cwd=None) -> None:
    log("$", " ".join(cmd))
    subprocess.check_call(cmd, cwd=cwd)


# ---------------- git ----------------

def update_clone(repo: Path, url: str, ref: str) -> None:
    """Привести клон к состоянию origin/<ref>.

    Если сеть недоступна, клон остаётся прежним: сайт из него всё равно
    соберётся, а на пустом томе это лучше, чем ничего."""
    if not (repo / ".git").is_dir():
        run(["git", "clone", "-q", "--depth", "1", "--branch", ref, url, str(repo)])
        return
    for attempt in range(3):
        try:
            run(["git", "fetch", "--prune", "origin"], cwd=repo)
            break
        except subprocess.CalledProcessError as exc:
            log("git fetch failed:", exc)
            if attempt == 2:
                log("publishing the clone as it is")
                return
            time.sleep(5)
    run(["git", "reset", "--hard", f"origin/{ref}"], cwd=repo)


# ---------------- Публикация ----------------

def books(repo: Path) -> List[str]:
    """Каталоги книг. Признак книги — metadata.json: рядом лежат ещё js/,
    work/, survey/, и у них есть свои index.html, которые пишет git."""
    return sorted(p.parent.name for p in repo.glob("*/metadata.json"))


def _chown_to_api(paths: Iterable[Path]) -> None:
    subprocess.check_call(["chown", "-R", f"{API_UID}:{API_UID}", *map(str, paths)])


def publish(repo: Path, public: Path) -> bool:
    """Раскатать клон на том. False — клон не похож на сайт, том не тронут."""
    docs = books(repo)
    if not docs or not (repo / "index.html").is_file():
        # rsync --delete из пустого или оборванного клона стёр бы сайт.
        log("clone does not look like the site; refusing to publish")
        return False

    # Служебные файлы прежней версии этого скрипта: лежали в клоне и вместе с
    # ним уезжали на сайт.
    for name in (".sync.lock", ".last_fingerprint"):
        (repo / name).unlink(missing_ok=True)

    # Исключённое rsync не только не копирует, но и не удаляет (без
    # --delete-excluded). Шаблон /*/index.html здесь не годится: под него
    # попали бы /work/ и /survey/.
    exclude = ["--exclude", "/.git", "--exclude", "/*/remarks/"]
    for doc in docs:
        exclude += ["--exclude", f"/{doc}/pages/", "--exclude", f"/{doc}/index.html"]
    run(["rsync", "-a", "--delete", *exclude, f"{repo}/", f"{public}/"])

    owned = []
    for doc in docs:
        for name in ("remarks", "pages"):
            (public / doc / name).mkdir(exist_ok=True)
        # Чего на томе ещё нет, берём из git: иначе новая книга (или весь сайт
        # на пустом томе) отвечала бы 404, пока API не нарисует страницы.
        # Существующие файлы --ignore-existing не трогает.
        seed = [str(repo / doc / name) for name in ("pages", "index.html")
                if (repo / doc / name).exists()]
        if seed:
            run(["rsync", "-a", "--ignore-existing", *seed, f"{public / doc}/"])
        owned += [public / doc / "remarks", public / doc / "pages"]
        if (public / doc / "index.html").exists():
            owned.append(public / doc / "index.html")
    _chown_to_api(owned)
    log("Publish complete")
    return True


def republish_signature(secret: str, timestamp: str) -> str:
    """Подпись запроса к API. Проверяет её main.internal_republish."""
    return hmac.new(secret.encode("utf-8"), f"republish:{timestamp}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def ask_api_to_republish(attempts: int = 12, delay: float = 5.0) -> bool:
    """Попросить API перерисовать страницы читателя.

    Не дождались — не беда: API делает то же самое на своём старте."""
    base = os.environ.get("API_INTERNAL_URL", "").rstrip("/")
    secret = os.environ.get("WEBHOOK_SECRET", "")
    if not base or not secret:
        log("API_INTERNAL_URL or WEBHOOK_SECRET is not set; pages are not redrawn")
        return False
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        timestamp = str(int(time.time()))
        request = urllib.request.Request(
            f"{base}/api/internal/republish", data=b"", method="POST",
            headers={"X-Sync-Timestamp": timestamp,
                     "X-Sync-Signature": republish_signature(secret, timestamp)})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                log("API republish:", response.status)
                return True
        except urllib.error.HTTPError as exc:
            log("API republish refused:", exc.code)
            if exc.code < 500 and exc.code != 429:
                return False
        except OSError as exc:
            log("API is not reachable:", exc)
    log("API did not answer; pages will be redrawn when it starts")
    return False


# ---------------- Очередь синхронизаций ----------------

#: «Нужна синхронизация». Флаг снимается ДО работы: push, пришедший посреди
#: неё, поднимет его снова и получит свой прогон. Прежняя версия такие вызовы
#: отбрасывала, хотя git fetch к тому моменту мог уже пройти.
sync_requested = threading.Event()


def request_sync() -> None:
    sync_requested.set()


def sync_once() -> None:
    update_clone(REPO_DIR, os.environ.get("GIT_REPO", ""), os.environ.get("GIT_REF") or "main")
    if publish(REPO_DIR, PUBLIC_DIR):
        ask_api_to_republish()


def run_next_sync() -> None:
    sync_requested.wait()
    sync_requested.clear()
    try:
        sync_once()
    except Exception as exc:
        log("sync failed:", exc)


def _worker() -> None:
    while True:
        run_next_sync()


# ---------------- Вебхук ----------------

#: Больше этого вебхук не читает. Тело события GitHub про один push — это
#: килобайты JSON. Предел стоит здесь, а не только в Caddy: маршрут открыт
#: наружу, тело читается в память целиком, и без предела один большой POST
#: стоит дороже тысячи обычных. Проверяется ДО чтения, по Content-Length:
#: читать гигабайт, чтобы потом отвергнуть его по подписи, незачем.
MAX_WEBHOOK_BODY = 256 * 1024


def verify_signature(secret: str, payload: bytes, signature_header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("utf-8"), signature_header.encode("utf-8"))


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code: int, body: bytes = b"") -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/webhook", "/.hooks/redpen-publish"):
            self._reply(404)
            return
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            # Мусор в заголовке прежде ронял обработчик исключением.
            log("bad Content-Length:", raw_length)
            self._reply(400)
            return
        if length < 0 or length > MAX_WEBHOOK_BODY:
            log("body too large:", length)
            self._reply(413)
            return
        payload = self.rfile.read(length)
        signature = self.headers.get("X-Hub-Signature-256", "")
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not secret or not verify_signature(secret, payload, signature):
            log("invalid signature")
            self._reply(401)
            return
        evt = self.headers.get("X-GitHub-Event", "")
        if evt and evt != "push":
            self._reply(202)
            return
        # Ответ раньше работы: отправитель вебхука результата не читает, а
        # git fetch и rsync могут идти минуты. Работает один поток-исполнитель.
        self._reply(202, b"accepted")
        request_sync()

    def log_message(self, fmt, *args):
        log(fmt % args)


def main() -> None:
    threading.Thread(target=_worker, name="sync", daemon=True).start()
    request_sync()
    # ThreadingHTTPServer, а не HTTPServer: одиночный сервер обслуживал по
    # одному соединению за раз, и одного медленного клиента хватало, чтобы
    # вебхук перестал отвечать. Маршрут открыт наружу (Caddy проксирует
    # /.hooks/redpen-publish), поэтому занять его может кто угодно.
    httpd = ThreadingHTTPServer(("0.0.0.0", 9000), Handler)
    log("Webhook server listening on :9000")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
