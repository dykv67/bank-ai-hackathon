"""Optional Chromium smoke test. Run with Playwright installed."""
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from service_support import cleanup_temporary, start_service


def exercise(page, url):
    page.goto(url + "/#assistant")
    field = page.locator("#message")

    def send(text):
        field.fill(text)
        field.press("Enter")
        expect(page.get_by_text("Обрабатываю запрос…", exact=True)).to_have_count(0)
        return page.locator(".explanation").last

    detected = send("Переведи денег")
    expect(detected).not_to_have_attribute("open", "")
    detected.locator(":scope > summary").click()
    expect(detected).to_contain_text("сумму, получателя")
    expect(detected).to_contain_text("Запросов записи в банк за этот шаг диалога: 0.")

    preview = send("Повтори платёж Север Снаб")
    preview.locator(":scope > summary").click()
    expect(preview).to_contain_text("Ожидает подтверждения")
    expect(preview).to_contain_text("<em>Вымышленное назначение</em>")
    expect(page.locator(".conversation em")).to_have_count(0)
    expect(preview).not_to_contain_text("HTTP 201")
    preview.get_by_text("Маршруты mock API", exact=True).click()
    expect(preview.get_by_text("GET /api/v1/clients/{id}/counterparties", exact=True)).to_be_visible()
    confirm = page.get_by_role("button", name="Подтвердить в симуляции")
    help_result = send("Почему требуется подтверждение?")
    expect(help_result).to_have_attribute("open", "")
    expect(confirm).to_be_enabled()

    page.get_by_role("button", name="Отмена", exact=True).click()
    expect(page.get_by_text("Повтор платежа отменён.", exact=True)).to_be_visible()
    cancelled = page.locator(".explanation").last
    cancelled.locator(":scope > summary").click()
    expect(cancelled.locator("li[data-state=skipped]")).to_have_count(3)

    forecast = send("Хватит ли денег до конца месяца?")
    forecast.locator(":scope > summary").click()
    expect(forecast).to_contain_text("Чтение баланса счёта")
    expect(forecast).to_contain_text("Чтение страницы истории счёта")
    error = send("Покажи прогноз до 31.02.2027")
    error.locator(":scope > summary").click()
    expect(error.locator("li[data-state=skipped]")).to_have_count(2)
    why = send("Что пошло не так?")
    expect(why).to_have_attribute("open", "")
    expect(why).to_contain_text("Укажите будущую дату")
    expect(why).not_to_contain_text("Чтение страницы истории счёта")
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
    new_payment = send("Переведи 480 BYN Север Снаб. Назначение: <em>Новый расчёт</em>")
    expect(page.get_by_text("Проверьте реквизиты нового платежа.", exact=True)).to_be_visible()
    expect(page.locator(".payment dd").filter(has_text="<em>Новый расчёт</em>")).to_be_visible()
    expect(page.locator(".conversation em")).to_have_count(0)
    new_payment.locator(":scope > summary").click()
    expect(new_payment).to_contain_text("Новый платёж")
    page.get_by_role("button", name="Отмена", exact=True).last.click()
    expect(page.get_by_text("Платёж отменён.", exact=True)).to_be_visible()


def verify_fill_error(page, url):
    page.goto(url + "/#assistant")
    field = page.locator("#message")
    field.fill("Повтори платёж Север Снаб")
    field.press("Enter")
    page.get_by_role("button", name="Подтвердить в симуляции").click()
    expect(page.get_by_text("Шаг «заполнение» прерван.", exact=False)).to_be_visible()
    breakdown = page.locator(".explanation").last
    breakdown.locator(":scope > summary").click()
    failed = breakdown.get_by_text("HTTP 500", exact=False)
    expect(failed).to_be_visible()
    skipped = breakdown.locator("li[data-state=skipped]").filter(has_text="Запрос на имитацию подписания")
    expect(skipped).to_contain_text("Не выполнено")
    expect(skipped.get_by_text("Выполнено", exact=True)).to_have_count(0)


def verify_completed_payment(page, url):
    page.goto(url + "/#assistant")
    field = page.locator("#message")
    field.fill("Переведи 480 BYN Север Снаб. Назначение: Демонстрация")
    field.press("Enter")
    page.get_by_role("button", name="Подтвердить в симуляции").click()
    expect(page.get_by_text("Исполнение пока не подтверждено", exact=False)).to_be_visible()
    field.fill("Отмена")
    field.press("Enter")
    expect(page.get_by_text("Текущий запрос отмены не изменил его состояние.", exact=False)).to_be_visible()
    page.get_by_role("link", name="Операции", exact=True).click()
    operations = page.locator("#operations")
    operation = operations.locator(".transaction").filter(has_text="Демонстрация")
    operation.locator("summary").click()
    expect(operation.get_by_text("Демонстрация", exact=True)).to_be_visible()


def main():
    with ExitStack() as cleanup:
        folder = tempfile.TemporaryDirectory()
        cleanup.callback(cleanup_temporary, folder)
        path = Path(folder.name)
        env = dict(os.environ, BANK_DEMO_DIR=folder.name, MOCK_SIGN_RESULT="accepted")
        env["MOCK_API_URL"] = start_service("mock_api", path, env, cleanup.callback)
        url = start_service("app", path, env, cleanup.callback)
        with closing(sqlite3.connect(path / "bank.sqlite")) as db, db:
            db.execute("UPDATE documents SET purpose=? WHERE id='DEMO-PAY-002'",
                       ("<em>Вымышленное назначение</em>",))
        with sync_playwright() as playwright:
            executable = os.environ.get("CHROMIUM_PATH")
            browser = playwright.chromium.launch(executable_path=executable)
            try:
                for width, height in ((360, 640), (1280, 800)):
                    page = browser.new_page(viewport={"width": width, "height": height})
                    exercise(page, url)
                    page.close()
                    print(f"{width}×{height}: chat explanation passed")
                with closing(sqlite3.connect(path / "bank.sqlite")) as db, db:
                    assert db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0] == 0
                    db.execute("""CREATE TRIGGER browser_fill BEFORE UPDATE OF purpose ON documents
                               BEGIN SELECT RAISE(ABORT,'simulated browser-test failure'); END""")
                page = browser.new_page(viewport={"width": 360, "height": 640})
                verify_fill_error(page, url)
                print("360×640: HTTP 500 and skipped signing passed")
                with closing(sqlite3.connect(path / "bank.sqlite")) as db, db:
                    db.execute("DROP TRIGGER browser_fill")
                page = browser.new_page(viewport={"width": 360, "height": 640})
                verify_completed_payment(page, url)
                print("360×640: new payment approved and shown in account history")
            finally:
                browser.close()
        with closing(sqlite3.connect(path / "bank.sqlite")) as db:
            assert db.execute("SELECT method FROM write_calls ORDER BY seq").fetchall() == [
                ("POST",), ("PATCH",), ("POST",), ("PATCH",), ("POST",)]


if __name__ == "__main__":
    main()
