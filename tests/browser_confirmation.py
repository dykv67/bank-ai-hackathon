"""Drive one-time payment authorization through the browser's own controls."""
from playwright.sync_api import expect


def enter_code(page, preview=None):
    target = preview if preview is not None else page
    target.get_by_role("button", name="Получить код").click()
    expect(page.locator("#code-status")).to_contain_text("Код в уведомлении")
    page.get_by_role("button", name="Открыть уведомление").click()
    code = page.locator(".notification-code").inner_text()
    page.get_by_role("button", name="Закрыть уведомления").click()
    page.locator("#code-value").fill(code)
    return page.get_by_role("button", name="Подтвердить кодом")
