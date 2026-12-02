"""Exercise the redesigned shell against the real local API, optionally capturing screens."""
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from browser_confirmation import enter_code
from service_support import ROOT, cleanup_temporary, start_service


def check_history_navigation(page, url):
    page.goto(url)
    expect(page.locator("#balance")).to_contain_text("BYN")
    pending = []

    def hold_history(route):
        if "limit=50" in route.request.url:
            pending.append(route)
        else:
            route.continue_()

    page.route("**/api/operations?*", hold_history)
    operations = page.get_by_role("link", name="Операции", exact=True)
    home = page.get_by_role("link", name="Главная", exact=True)
    operations.click()
    expect(page.locator("#history .loading-state")).to_be_visible()
    home.click()
    operations.click()
    expect(page.locator("#history .loading-state")).to_be_visible()
    assert len(pending) == 1
    pending[0].continue_()
    first = page.locator("#history .transaction").first
    first.locator("summary").click()
    expect(first.locator(".transaction-details")).to_be_visible()
    page.evaluate("window.scrollTo(0, 420)")
    home.click()
    expect(home).to_have_attribute("aria-current", "page")
    operations.click()
    expect(operations).to_have_attribute("aria-current", "page")
    assert abs(page.evaluate("window.scrollY") - 420) < 3
    expect(first).to_have_attribute("open", "")
    page.unroute("**/api/operations?*", hold_history)


def check_chat_scroll(page, message):
    conversation = page.locator(".conversation")
    for _ in range(2):
        message.fill("Почему?")
        message.press("Enter")
        expect(page.locator(".pending")).to_have_count(0)
    assert conversation.evaluate("(node) => node.scrollHeight - node.clientHeight > 160")
    pending = []

    def hold_reply(route):
        pending.append(route)

    page.route("**/api/chat", hold_reply)
    message.fill("Почему?")
    message.press("Enter")
    expect(page.locator(".pending")).to_be_visible()
    position = conversation.evaluate("""async node => {
        node.scrollTop = 42;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return node.scrollTop;
    }""")
    assert position == 42 and len(pending) == 1
    pending[0].continue_()
    expect(page.locator(".pending")).to_have_count(0)
    page.unroute("**/api/chat", hold_reply)
    expect(conversation).to_be_visible()
    assert abs(conversation.evaluate("(node) => node.scrollTop") - position) < 3
    page.get_by_role("link", name="Главная", exact=True).click()
    page.get_by_role("link", name="Помощник", exact=True).click()
    assert abs(conversation.evaluate("(node) => node.scrollTop") - position) < 3


def check_keyboard_and_entrance(page, url, reduced=False):
    page.emulate_media(reduced_motion="reduce" if reduced else "no-preference")
    page.add_init_script("""(() => {
        const original = Element.prototype.animate;
        Element.prototype.animate = function (...args) {
            this.dataset.entryCount = Number(this.dataset.entryCount || 0) + 1;
            return original.apply(this, args);
        };
    })()""")
    page.goto(url + "/#assistant")
    message = page.locator("#message")
    tabs = page.locator(".tabs")
    expect(page.get_by_role("button", name="Прогноз", exact=True)).to_be_enabled()
    message.focus()
    for height in (800, 720, 470):
        page.set_viewport_size({"width": 390, "height": height})
        expect(page.locator("html")).to_have_attribute("style", re.compile(f"--viewport: {height}px"))
        expect(message).to_be_in_viewport(ratio=1)
    expect(tabs).to_be_hidden()

    def send(text):
        message.fill(text)
        message.press("Enter")

    send("Повтори платёж по УНП 000100012")
    preview = page.locator(".payment").last
    confirm = preview.get_by_role("button", name="Получить код")
    expect(confirm).to_be_enabled()
    expect(message).to_be_focused()
    expect(tabs).to_be_hidden()
    confirm.evaluate("node => node.scrollIntoView({block: 'center'})")
    expect(confirm).to_be_in_viewport(ratio=1)
    count = 0 if reduced else 1
    assert preview.evaluate("(node) => Number(node.dataset.entryCount || 0)") == count
    assert page.locator(".message.user").last.evaluate("(node) => Number(node.dataset.entryCount || 0)") == count
    expect(message).to_be_focused()

    for height in (580, 750, 844):
        page.set_viewport_size({"width": 390, "height": height})
        expect(page.locator("html")).to_have_attribute("style", re.compile(f"--viewport: {height}px"))
        expect(message).to_be_in_viewport(ratio=1)
    expect(tabs).to_be_visible()
    for _ in range(2):
        page.get_by_role("link", name="Главная", exact=True).click()
        page.get_by_role("link", name="Помощник", exact=True).click()
        expect(page.locator("#assistant")).to_be_visible()
    assert preview.evaluate("(node) => Number(node.dataset.entryCount || 0)") == count

    send("Хватит ли денег до конца месяца?")
    forecast = page.locator(".payment").filter(has=page.locator(".forecast-chart")).last
    expect(forecast).to_be_visible()
    assert forecast.evaluate("(node) => Number(node.dataset.entryCount || 0)") == count


def check_full_chat(page, url, width, height):
    page.goto(url + "/#assistant")
    field = page.locator("#message")
    menu = page.get_by_role("button", name="Быстрые действия", exact=True)
    expect(menu).to_be_enabled()
    conversation = page.locator(".conversation")
    bounds = conversation.bounding_box()
    assert bounds["height"] >= height * (.7 if width == 390 else .6)
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    expect(page.get_by_role("heading", name="Помощник", exact=True)).to_have_count(1)
    expect(page.locator("#chat-account-currency")).to_have_text("BYN")
    one_line = field.bounding_box()["height"]
    if width == 390:
        page.locator("#chat-account").click()
        profile = page.locator("#profile")
        original = profile.input_value()
        alternate_label = profile.locator("option").nth(1).text_content()
        profile.select_option(index=1)
        expect(page.locator("#home-profile")).to_have_text(alternate_label)
        profile.select_option(original)
        expect(page.locator("#chat-account-currency")).to_have_text("BYN")
        page.get_by_role("button", name="Закрыть настройки").click()
    menu.click()
    sheet = page.get_by_role("dialog", name="Быстрые действия")
    expect(sheet).to_be_visible()
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    menu.click()
    sheet.get_by_role("button", name="Повторить платёж").click()
    expect(field).to_have_value("Повтори последний платёж поставщику")
    expect(conversation.locator(".message.user")).to_have_count(0)
    field.fill("Строка")
    field.press("End")
    field.press("Shift+Enter")
    expect(field).to_have_value("Строка\n")
    field.fill("Одна\nДве\nТри\nЧетыре\nПять\nШесть")
    expect(field).to_be_focused()
    page.wait_for_function("() => document.querySelector('#message').offsetHeight > 70")
    assert one_line >= 48 and field.bounding_box()["height"] <= 106
    assert field.evaluate("node => node.scrollHeight > node.clientHeight")
    expect(conversation.locator(".message.user")).to_have_count(0)
    draft = "Найди последний платёж\nСевер Снаб"
    field.fill(draft)
    page.route("**/api/chat", lambda route: route.abort())
    field.press("Enter")
    expect(conversation.locator(".message.failure")).to_be_visible()
    expect(field).to_have_value(draft)
    expect(page.locator("#chat-start")).to_be_hidden()
    expect(page.get_by_role("button", name="Восстановить соединение")).to_be_visible()


def check_business_and_voice(page, url):
    page.add_init_script("""window.FormaVoice = {
        available: () => true,
        start: attempt => window.formaVoiceEvent({attempt, type: "result", text: "Повтори платёж Север Снаб"}),
        stop: () => {},
        cancel: () => {}
    };""")
    page.goto(url + "/#assistant")
    field = page.locator("#message")
    mic = page.get_by_role("button", name="Голосовой ввод")
    mic.click()
    expect(field).to_have_value("Повтори платёж Север Снаб")
    expect(page.locator(".message.user")).to_have_count(0)
    field.press("Enter")
    expect(page.get_by_role("button", name="Получить код")).to_be_enabled()
    expect(mic).to_be_disabled()

    def ask(text, title):
        cards = page.locator(".business-card")
        expected = cards.count() + 1
        field.fill(text)
        field.press("Enter")
        expect(cards).to_have_count(expected)
        card = cards.last
        expect(card.get_by_role("heading", name=title, exact=True)).to_be_visible()
        return card

    ask("Пульс бизнеса", "Пульс бизнеса")
    scenario = ask("Что, если я завтра потрачу 500 BYN?", "Что, если?")
    expect(scenario.get_by_role("slider")).to_be_visible()
    ask("Добавь 100 BYN поступлений через неделю", "Что, если?")
    ask("Какие расходы меня ждут в ближайшие две недели?", "Календарь расходов")


def check_confirmed_payment_after_paging(page, url):
    page.goto(url + "/#operations")
    page.get_by_role("button", name="Более ранние").click()
    expect(page.get_by_role("button", name="Более новые")).to_be_visible()
    page.get_by_role("link", name="Помощник", exact=True).click()
    message = page.locator("#message")
    message.fill("Повтори платёж по УНП 000100012")
    message.press("Enter")
    enter_code(page).click()
    result = page.locator(".result-card")
    expect(result).to_contain_text("Принят в симуляции")
    document = result.locator("small").inner_text()
    page.get_by_role("link", name="Операции", exact=True).click()
    operation = page.locator("#history .transaction").filter(has_text="Документ " + document)
    expect(operation.locator("[data-status='17020']")).to_be_visible()
    expect(page.get_by_role("button", name="Более ранние")).to_be_visible()
    expect(page.get_by_role("button", name="Более новые")).to_have_count(0)


def exercise(page, context, url, output):
    page.goto(url)
    tabbar = page.locator(".tabs")
    assert tabbar.evaluate("(node) => Math.abs(node.getBoundingClientRect().bottom - innerHeight) <= 1")
    expect(page.locator("#balance")).to_contain_text("BYN")
    expect(page.locator("#recent .transaction")).to_have_count(4)
    if output:
        page.wait_for_load_state("networkidle")
        page.screenshot(path=output / "01-home.png")

    page.get_by_role("button", name="Переключить счёт").click()
    expect(page.locator("#settings")).to_be_visible()
    account = page.locator("#account")
    previous = account.input_value()
    alternative = account.locator("option").nth(1).get_attribute("value")
    account.select_option(alternative)
    expect(page.locator("#account-caption")).to_contain_text(alternative)
    account.select_option(previous)
    expect(page.locator("#account-caption")).to_contain_text(previous)
    page.locator("#theme").select_option("dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.get_by_role("button", name="Закрыть настройки").click()
    page.get_by_role("link", name="Операции", exact=True).click()
    expect(page.locator("#history .day-heading").first).to_be_visible()
    first = page.locator("#history .transaction").first
    first.locator("summary").click()
    expect(first.locator(".transaction-details")).to_be_visible()
    if output:
        page.screenshot(path=output / "03-operations.png")
    page.get_by_role("button", name="Более ранние").click()
    expect(page.get_by_role("button", name="Более новые")).to_be_visible()
    page.get_by_role("button", name="Более новые").click()
    expect(page.get_by_role("button", name="Более ранние")).to_be_visible()

    page.get_by_role("button", name="Настройки", exact=True).click()
    page.locator("#theme").select_option("light")
    page.get_by_role("button", name="Закрыть настройки").click()
    page.get_by_role("link", name="Помощник", exact=True).click()
    page.get_by_role("button", name="Прогноз", exact=True).click()
    page.locator("#message").press("Enter")
    plot = page.locator(".forecast-chart")
    expect(plot).to_be_visible()
    slider = plot.get_by_role("slider")
    before = plot.locator("output").inner_text()
    slider.focus()
    slider.press("Home")
    expect(plot.locator("output")).not_to_have_text(before)
    slider.blur()
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
    page.locator(".conversation").evaluate("(el) => {el.scrollTop = el.querySelector('.payment').offsetTop - el.offsetTop}")
    if output:
        page.screenshot(path=output / "02-assistant.png")

    message = page.locator("#message")
    message.focus()
    page.set_viewport_size({"width": 390, "height": 520})
    expect(tabbar).to_be_hidden()
    expect(message).to_be_in_viewport()
    message.blur()
    page.set_viewport_size({"width": 390, "height": 844})
    expect(tabbar).to_be_visible()
    check_chat_scroll(page, message)

    # Use an exact generated recipient such that the server can prepare a preview.
    message.fill("Повтори платёж по УНП 000100012")
    message.press("Enter")
    confirm = page.get_by_role("button", name="Получить код")
    expect(confirm).to_be_enabled()
    submit = enter_code(page)
    context.set_offline(True)
    submit.click()
    expect(page.get_by_text("Решение могло дойти до сервера", exact=False)).to_be_visible()
    expect(confirm).to_be_disabled()
    expect(page.get_by_role("button", name="Проверить статус платежа")).to_be_visible()
    context.set_offline(False)
    page.get_by_role("button", name="Восстановить соединение").click()
    expect(page.get_by_text("Соединение восстановлено.", exact=False)).to_be_visible()
    expect(confirm).to_be_disabled()
    status = page.get_by_role("button", name="Проверить статус платежа")
    expect(status).to_be_visible()
    status.click()
    expect(page.get_by_text("В этом контексте нет платежа с неизвестным результатом.")).to_be_visible()
    expect(status).to_be_hidden()


def main():
    output = Path(os.environ["SCREENSHOT_DIR"]) if os.environ.get("SCREENSHOT_DIR") else None
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        temporary = tempfile.TemporaryDirectory()
        cleanup.callback(cleanup_temporary, temporary)
        path = Path(temporary.name)
        subprocess.run([sys.executable, "-B", "-m", "generate_demo", "--directory", str(path),
                        "--seed", "8271", "--as-of", "2026-12-01"], cwd=ROOT, check=True,
                       stdout=subprocess.DEVNULL)
        env = dict(os.environ, BANK_DEMO_DIR=str(path), MOCK_SIGN_RESULT="accepted")
        env["MOCK_API_URL"] = start_service("mock_api", path, env, cleanup.callback)
        url = start_service("app", path, env, cleanup.callback)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"))
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
                exercise(context.new_page(), context, url, output)
                check_history_navigation(context.new_page(), url)
                for reduced in (False, True):
                    page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
                    check_keyboard_and_entrance(page, url, reduced)
                    page.close()
                for width, height in ((320, 568), (360, 640), (390, 844), (412, 915), (1280, 800)):
                    page = browser.new_page(viewport={"width": width, "height": height},
                                            is_mobile=width < 750, has_touch=width < 750)
                    check_full_chat(page, url, width, height)
                    page.close()
                voice_page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
                check_business_and_voice(voice_page, url)
                voice_page.close()
                with closing(sqlite3.connect(path / "bank.sqlite")) as db:
                    assert db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0] == 0
                check_confirmed_payment_after_paging(context.new_page(), url)
            finally:
                browser.close()
        with closing(sqlite3.connect(path / "bank.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0] == 3
    print("Mobile Chromium: dashboard, account switching, theme, pagination, chart, keyboard,")
    print("safe reconnect, preserved scroll positions, fresh payment history, single entry and reduced motion passed")


if __name__ == "__main__":
    main()
