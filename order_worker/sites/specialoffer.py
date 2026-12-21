"""스페셜오퍼 주문서 자동 다운로드
경로: 로그인 > 마이페이지 이동 > 팝업 닫기 > 입금완료 메뉴 > 발주확인 > 배송준비 메뉴 > 엑셀 저장
"""
import asyncio
import os
from urllib.parse import urlsplit
from playwright.async_api import Error as PlaywrightError, Page, async_playwright
from order_worker import config
from order_worker.sites.utils import DOWNLOAD_DIR, upload_to_intranet

SITE_CODE = "special"
LABEL = "스페셜오퍼"
USER_ID = "jupraha"
PASSWORD = "hare2580@@"
NAVIGATION_TIMEOUT_MS = 60000
NAVIGATION_ATTEMPTS = 2
EXCEL_DOWNLOAD_SELECTOR = 'a[href*="seller_odr_excel.php?code=seller_odr_3"]'


async def _login_form_ready_after_navigation_timeout(page: Page, url: str) -> bool:
    requested = urlsplit(url)
    if requested.hostname != "specialoffer.kr" or requested.path.rstrip("/") != "/bbs/login.php":
        return False

    current_url = getattr(page, "url", "")
    if not isinstance(current_url, str):
        return False
    current = urlsplit(current_url)
    if current.hostname != "specialoffer.kr" or current.path.rstrip("/") != "/bbs/login.php":
        return False

    try:
        return await page.locator("#login_id").is_visible()
    except Exception:
        return False


async def goto_with_retry(
    page: Page,
    url: str,
    attempts: int = NAVIGATION_ATTEMPTS,
    *,
    timeout_ms: int = NAVIGATION_TIMEOUT_MS,
    retry_delay_ms: int = 1000,
) -> None:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=timeout_ms,
            )
            return
        except PlaywrightError as exc:
            last_error = exc
            if await _login_form_ready_after_navigation_timeout(page, url):
                print(f"  [{LABEL}] DOMContentLoaded 대기 시간 초과 후 로그인 양식 확인 완료")
                return
            if attempt >= attempts:
                raise
            print(f"  [{LABEL}] 페이지 이동 재시도 {attempt}/{attempts}: {url}")
            await page.wait_for_timeout(retry_delay_ms * attempt)
    raise RuntimeError(f"페이지 이동 실패: {url} / {last_error}")


async def find_visible_excel_button(page: Page):
    """반응형 화면에 중복 렌더링된 버튼 중 실제 표시 버튼을 찾는다."""
    candidates = page.locator(EXCEL_DOWNLOAD_SELECTOR)
    candidate_count = await candidates.count()
    for index in range(candidate_count):
        candidate = candidates.nth(index)
        if await candidate.is_visible():
            return candidate
    return None

async def run_one(page, context):
    print(f"PROGRESS: [{LABEL}] 로그인 중...")
    await goto_with_retry(page, "https://specialoffer.kr/bbs/login.php")
    
    # 로그인 정보 입력
    await page.fill("#login_id", USER_ID)
    await page.fill("#login_pw", PASSWORD)
    await page.click("#login_fld > dl > dd:nth-child(5) > button", no_wait_after=True)
    try:
        await page.wait_for_url(
            lambda url: "/bbs/login.php" not in url,
            wait_until="domcontentloaded",
            timeout=NAVIGATION_TIMEOUT_MS,
        )
    except PlaywrightError as exc:
        if "/bbs/login.php" in page.url:
            raise RuntimeError("로그인 후 페이지 이동을 확인하지 못했습니다.") from exc
    print(f"PROGRESS: [{LABEL}] 로그인 완료")

    # 관리자/마이페이지 이동
    await goto_with_retry(page, "https://specialoffer.kr/mypage/page.php?code=seller_main")

    # 팝업 닫기
    try:
        popup_close = "#modal > h1 > button"
        if await page.locator(popup_close).count() > 0:
            await page.click(popup_close)
            print(f"PROGRESS: [{LABEL}] 팝업 닫기 완료")
    except:
        pass

    # 다이얼로그 자동 수락 (발주확인 클릭 시 등)
    page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))

    # 1. 입금완료(배송요청) 클릭 및 발주확인
    print(f"PROGRESS: [{LABEL}] 입금완료 메뉴 이동 중...")
    await goto_with_retry(
        page,
        "https://specialoffer.kr/mypage/page.php?code=seller_odr_2",
    )

    # 전체 체크박스 클릭 후 발주확인 (주문이 있을 때만)
    order_checkboxes = page.locator('input[name="chk[]"]')
    order_count = await order_checkboxes.count()
    if order_count > 0:
        print(f"PROGRESS: [{LABEL}] 신규 주문 {order_count}건, 배송준비 처리 중...")
        for checkbox in await page.locator('input[name="it_sel[]"]').all():
            await checkbox.check()
        for checkbox in await order_checkboxes.all():
            await checkbox.check()
        await page.locator('input[type="submit"][value="배송준비"]').click()
        await page.wait_for_load_state("domcontentloaded")
        remaining_count = await page.locator('input[name="chk[]"]').count()
        if remaining_count >= order_count:
            raise RuntimeError(
                f"배송준비 상태 변경을 확인하지 못했습니다. "
                f"처리 전 {order_count}건, 처리 후 {remaining_count}건"
            )
        print(f"PROGRESS: [{LABEL}] 배송준비 처리 완료: {order_count - remaining_count}건")

    # 2. 배송준비 클릭
    print(f"PROGRESS: [{LABEL}] 배송준비 메뉴 이동 중...")
    await goto_with_retry(
        page,
        "https://specialoffer.kr/mypage/page.php?code=seller_odr_3",
    )

    # 3. 검색결과 엑셀저장
    print(f"PROGRESS: [{LABEL}] 엑셀 다운로드 시도 중...")
    shipping_order_count = await page.locator('input[name="chk[]"]').count()
    if shipping_order_count == 0:
        print(f"  [{LABEL}] 배송준비 주문 없음")
        return {
            "site": LABEL,
            "success": True,
            "noData": True,
            "totalRows": 0,
            "insertedCount": 0,
        }

    try:
        button = await find_visible_excel_button(page)
        if button is None:
            raise RuntimeError(
                f"배송준비 주문 {shipping_order_count}건이 있지만 엑셀 저장 버튼을 찾지 못했습니다."
            )

        async with page.expect_download(timeout=30000) as dl:
            await button.click(no_wait_after=True, timeout=15000)
            
        download = await dl.value
        save_path = os.path.join(DOWNLOAD_DIR, download.suggested_filename or "specialoffer_orders.xls")
        await download.save_as(save_path)
        print(f"PROGRESS: [{LABEL}] 다운로드 완료: {save_path}")
        
        result = upload_to_intranet(save_path, SITE_CODE)
        return {"site": LABEL, **result}
    except Exception as e:
        print(f"  [{LABEL}] 엑셀 다운로드 실패: {str(e)}")
        return {"site": LABEL, "success": False, "error": str(e)}

async def run():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=config.HEADLESS)
        context = await browser.new_context(accept_downloads=True)
        page = await context.new_page()
        page.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
        try:
            r = await run_one(page, context)
        except Exception as e:
            r = {"site": LABEL, "success": False, "error": str(e)}
        await browser.close()
    return [r]
