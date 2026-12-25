"""Приёмка очереди и карточки в /work/ на локальном стенде.

Проверяет то, что нашла ревизия 2026-12: «Принять» действительно публикует
черновик, «Отложить» различает одинаковые id на разных страницах, счётчик
показывает весь остаток, а две вкладки не затирают правки друг друга.

    python3 tests/manual/editor_app_stand.py <каталог-сборки> &   # ждать READY
    python3 tests/manual/queue_acceptance.py

Требует playwright с chromium. Стенд надо поднять заново перед каждым прогоном:
сценарий рассчитывает на базу без черновиков.
"""
import json
import os
import sys

from playwright.sync_api import sync_playwright

SP = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(SP, "stand.json")))
BASE = "http://127.0.0.1:%d" % cfg["static"]
WORK = BASE + "/work/?api=%d" % cfg["static"]
DOC = "medinsky11klass"
failed = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra) if extra else ""))
    if not cond:
        failed.append(name)


SEND = """async ([method, path, body]) => {
  const csrf = await (await fetch('/api/auth/csrf', {credentials:'include'})).json();
  const res = await fetch(path, {method, credentials:'include',
    headers:{'Content-Type':'application/json','X-CSRF-Token':csrf.csrfToken},
    body: body ? JSON.stringify(body) : undefined});
  return {status: res.status, body: await res.json()};
}"""
GET = "async (p) => (await fetch(p, {credentials:'include'})).json()"


def remark(page, page_key, remark_id):
    return page.evaluate(GET, "/api/remarks/%s/%s/%s" % (DOC, page_key, remark_id))


with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1500, "height": 1000})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(WORK)
    page.evaluate("""async () => { await fetch('/api/auth/login', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({token:'stand-token'}), credentials:'include'}); }""")

    # 101 черновик — на один больше порции очереди; у двух одинаковый id.
    created = page.evaluate("""async (doc) => {
      const csrf = await (await fetch('/api/auth/csrf', {credentials:'include'})).json();
      const send = (key, id) => fetch('/api/editor/' + doc + '/' + key, {method:'POST',
        credentials:'include',
        headers:{'Content-Type':'application/json','X-CSRF-Token':csrf.csrfToken},
        body: JSON.stringify({id, kind:'major', text:'Черновик ' + id + ' стр. ' + key,
                              status:'draft', coords:[200,200]})});
      // API отдаёт сначала свежие, поэтому пара тёзок создаётся последней.
      let ok = 0;
      for (let i = 0; i < 99; i++) ok += (await send('072', 'q-' + i)).ok;
      ok += (await send('070', 'q-same')).ok + (await send('071', 'q-same')).ok;
      return ok;
    }""", DOC)
    check("черновики созданы", created == 101, created)

    page.goto(WORK + "#/queue")
    page.reload()
    page.wait_for_function("() => /из/.test(document.getElementById('q-progress').textContent)")
    progress = page.inner_text("#q-progress")
    check("счётчик показывает весь остаток", "1 из 100" in progress and "всего 101" in progress, progress)
    check("для черновика предложена публикация", page.input_value("#q-status") == "published")

    def current():
        return page.inner_text("#q-text")

    first = current()
    check("первым идёт черновик стр. 070", "стр. 070" in first, first)
    page.click("#q-skip")
    page.wait_for_function("(t) => document.getElementById('q-text').textContent !== t", arg=first)
    second = current()
    check("вторым идёт тёзка со стр. 071", "стр. 071" in second, second)

    # «Отложить» относится к стр. 070, тёзка со стр. 071 остаётся в начале.
    page.click("a[href='#/']:visible >> nth=0")
    page.wait_for_selector("#view-sections:not([hidden])")
    page.goto(WORK + "#/queue")
    page.wait_for_selector("#view-queue:not([hidden])")
    page.wait_for_function("() => document.getElementById('q-text').textContent.includes('стр. 071')")
    check("отложенный ушёл в конец, тёзка — нет", True)

    page.click("#q-accept")
    page.wait_for_function("() => !document.getElementById('q-text').textContent.includes('стр. 071')")
    check("«Принять» публикует черновик", remark(page, "071", "q-same")["remark"]["status"] == "published")
    check("отложенный остался черновиком", remark(page, "070", "q-same")["remark"]["status"] == "draft")

    accepted_text = current()
    page.select_option("#q-status", "draft")
    page.click("#q-accept")
    page.wait_for_function("(t) => document.getElementById('q-text').textContent !== t", arg=accepted_text)
    check("оставленный черновиком не назван принятым",
          "Оставлено черновиком" in page.inner_text("body"))

    # --- две вкладки правят один черновик ---
    card = WORK + "#/ann/%s/070/q-same" % DOC
    other = ctx.new_page()
    for tab in (page, other):
        tab.goto(card)
        tab.reload()
        tab.wait_for_function("() => document.getElementById('f-text').value.includes('q-same')")
        tab.wait_for_load_state("networkidle")
    page.fill("#f-text", "правка первой вкладки")
    page.click("#f-save")
    page.wait_for_function("() => document.body.innerText.includes('Сохранено.')")
    other.fill("#f-text", "правка второй вкладки")
    other.click("#f-save")
    other.wait_for_function("() => document.body.innerText.includes('успели изменить')")
    check("вторая вкладка получила отказ", True)
    check("правка первой вкладки цела",
          remark(page, "070", "q-same")["remark"]["text"] == "правка первой вкладки")
    check("текст второй вкладки остался в поле",
          other.input_value("#f-text") == "правка второй вкладки")

    page.wait_for_load_state("networkidle")
    page.fill("#f-text", "вторая правка подряд")
    page.click("#f-save")
    page.wait_for_function("() => document.getElementById('f-save').disabled")
    page.wait_for_load_state("networkidle")
    check("подряд из одной вкладки сохраняется без отказа",
          remark(page, "070", "q-same")["remark"]["text"] == "вторая правка подряд")

    check("ошибок в консоли нет", not errors, errors)
    browser.close()

print("\n=== ИТОГ: провалено %d ===" % len(failed))
sys.exit(1 if failed else 0)
