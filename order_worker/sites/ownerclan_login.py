from urllib.parse import urlsplit

import re

from playwright.async_api import Error, Page

LOGIN_URL = "https://ownerclan.com/V2/member/loginform.php"
VENDER_URL = "https://ownerclan.com/vender/"


def is_supplier_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.hostname in {"ownerclan.com", "www.ownerclan.com"}
            and parsed.path.startswith("/vender/")
            and not parsed.path.startswith("/vender/login"))


async def login_supplier(page: Page, user_id: str, password: str) -> None:
    await page.goto(LOGIN_URL, wait_until="domcontentloaded")
    form = page.locator('form:has(input[name="passwd"])')
    await form.locator('input[name="id"]').fill(user_id)
    await form.locator('input[name="passwd"]').fill(password)
    await form.locator('[type="submit"]:visible').click(no_wait_after=True)
    supplier = page.get_by_text("공급사회원으로 이용", exact=True)
    signed_in = page.get_by_text("로그아웃", exact=True)
    await supplier.or_(signed_in).filter(visible=True).first.wait_for(timeout=20000)
    if await supplier.first.is_visible():
        await supplier.first.click(no_wait_after=True)
        await signed_in.first.wait_for(timeout=20000)

    link = page.locator("a:visible").filter(has_text=re.compile(r"공급사\s*시스템")).first
    try:
        # Keep the authenticated page used by all downstream operations.
        await link.evaluate("a => a.target = '_self'", timeout=5000)
        await link.click(timeout=5000)
        await page.wait_for_url(is_supplier_url, wait_until="domcontentloaded", timeout=8000)
        if not await page.locator('input[name="passwd"]').first.is_visible():
            return
    except Error:
        if page.is_closed():
            raise

    for attempt in range(3):
        response = await page.goto(VENDER_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(1000)
        if response and response.ok and is_supplier_url(page.url):
            if not await page.locator('input[name="passwd"]').first.is_visible():
                return
    raise RuntimeError("오너클랜 공급사시스템 진입 실패 (3회)")
