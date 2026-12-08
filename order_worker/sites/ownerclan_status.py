from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from typing import Any

from playwright.async_api import Browser, Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from order_worker import config
from order_worker.sites.ownerclan import ACCOUNTS
from order_worker.sites.status_utils import ProductNotFound, failed, product_not_found


MANAGEMENT_URL = "https://ownerclan.com/vender/product_myprd.php"
LOGIN_URL = "https://ownerclan.com/vender/login.php"
DISCONTINUED_MESSAGE = "단종 · 재등록 필요"


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _target_tokens(option_name: str) -> list[str]:
    return [_normalize(value) for value in re.split(r"\s*(?:/|\||,)\s*", option_name) if value.strip()]


def option_values_match(option_name: str, remote_values: list[str]) -> bool:
    target = _target_tokens(option_name)
    remote = [_normalize(value) for value in remote_values if value.strip()]
    if not target:
        return False
    if len(target) == 1:
        return target[0] in remote
    return target == remote


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def option_payload_has_status(raw_payload: str, option_name: str, wanted: str) -> bool:
    """Confirm the *target* option in the editor payload, not any sold-out row."""
    try:
        payload = json.loads(raw_payload)
    except (TypeError, ValueError):
        return False
    target = _target_tokens(option_name)
    wanted_normalized = _normalize(wanted)
    for node in _walk_dicts(payload):
        status = next(
            (
                _normalize(str(node[key]))
                for key in ("status", "sale_status", "opStatus")
                if node.get(key) is not None
            ),
            "",
        )
        if status != wanted_normalized:
            continue
        serialized = _normalize(json.dumps(node, ensure_ascii=False))
        if target and all(token in serialized for token in target):
            return True
    return False


def row_has_status(row_text: str, wanted: str) -> bool:
    """Match a status cell without treating a product name as the status."""
    wanted_normalized = _normalize(wanted)
    wanted_compact = re.sub(r"[\s\u200b\ufeff]+", "", wanted_normalized)
    for line in re.split(r"[\r\n\t]+", row_text):
        normalized = _normalize(line)
        compact = re.sub(r"[\s\u200b\ufeff]+", "", normalized)
        if compact == wanted_compact:
            return True
        # Some Ownerclan layouts include the column label in the cell rather
        # than exposing the selected status as a standalone line.
        if re.search(rf"(?:판매|상품)?상태[:：]?{re.escape(wanted_compact)}$", compact):
            return True
    return False


async def row_has_remote_status(row, wanted: str) -> bool:
    """Read both rendered text and selected option labels from a product row."""
    if row_has_status(await row.inner_text(), wanted):
        return True

    for cell_text in await row.locator(":scope > td").all_text_contents():
        if row_has_status(cell_text, wanted):
            return True

    selected_options = row.locator("select option:checked")
    for index in range(await selected_options.count()):
        if row_has_status(await selected_options.nth(index).inner_text(), wanted):
            return True

    # A status rendered through a custom span may not be included in the row's
    # visible text while a table update is settling. Check common status hooks
    # as a final fallback, still requiring an exact status value.
    for selector in ("[data-status]", ".status", ".sale-status", ".product-status"):
        candidates = row.locator(selector)
        for index in range(await candidates.count()):
            candidate = candidates.nth(index)
            values = [await candidate.inner_text()]
            data_status = await candidate.get_attribute("data-status")
            if data_status:
                values.append(data_status)
            if any(row_has_status(value, wanted) for value in values):
                return True
    return False


def discontinued_result(site: str, site_code: str, action: str, product_code: str) -> dict[str, Any]:
    return {
        "site": site,
        "siteCode": site_code,
        "action": action,
        "productCode": product_code,
        "success": False,
        "discontinued": True,
        "currentStatus": "단종",
        "message": DISCONTINUED_MESSAGE,
    }


async def _select_product_name_search(page: Page) -> None:
    search_type = page.locator('select[name="s_check"]:visible').first
    await search_type.wait_for(state="visible", timeout=10000)
    # 오너클랜 검색폼의 내부 value가 변경될 수 있으므로 고정 value가
    # 아니라 현재 화면에 표시되는 검색 기준명으로 상품명 검색을 선택한다.
    options = await search_type.locator("option").evaluate_all(
        "els => els.map(option => ({ value: option.value, text: (option.textContent || '').trim() }))"
    )
    product_name_option = next(
        (
            option
            for option in options
            if str(option.get("text") or "").strip() == "상품명"
        ),
        None,
    )
    if product_name_option is None:
        product_name_option = next(
            (
                option
                for option in options
                if "상품명" in str(option.get("text") or "")
            ),
            None,
        )
    if product_name_option is not None:
        await search_type.select_option(str(product_name_option["value"]))
        return

    # 이전 화면과 테스트용 페이지가 표시명 없이 기존 value만 제공하는
    # 경우에는 호환성을 위해 예전 값을 마지막 fallback으로 사용한다.
    await search_type.select_option("model")


async def _accept_dialog(dialog) -> None:
    await dialog.accept()


async def _stop_loading(page: Page) -> None:
    try:
        await page.evaluate("window.stop()")
    except Exception:
        pass


async def _click_product_search(page: Page, timeout_seconds: float = 10.0) -> None:
    """Click the current product-search control across Ownerclan layouts."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        controls = page.locator(
            'button:visible, input[type="button"]:visible, input[type="submit"]:visible'
        )
        for index in range(await controls.count()):
            control = controls.nth(index)
            labels = [
                await control.inner_text(),
                await control.get_attribute("value") or "",
                await control.get_attribute("aria-label") or "",
                await control.get_attribute("title") or "",
            ]
            onclick = (await control.get_attribute("onclick") or "").casefold()
            if "searchprd" in onclick or any(_normalize(label) == "검색" for label in labels):
                await control.click()
                return
        await asyncio.sleep(0.25)
    raise RuntimeError(f"오너클랜 상품 검색 버튼을 찾지 못했습니다: {page.url}")


async def _find_product_result(page: Page, product_code: str):
    """Find the one visible result row containing the requested intranet code."""
    edit_links = page.locator('a[href*="GoPrdinfo"]:visible')
    matches = []
    for index in range(await edit_links.count()):
        edit_link = edit_links.nth(index)
        row = edit_link.locator("xpath=ancestor::tr[1]")
        row_text = await row.inner_text()
        if _normalize(product_code) in _normalize(row_text):
            matches.append((row, edit_link))
    return matches, await edit_links.count()


async def _goto(page: Page, url: str) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        # 오너클랜은 화면이 준비된 뒤에도 광고/추적 리소스 연결이 남아
        # 탐색 완료가 지연될 수 있다. 필요한 DOM이 있으면 계속 진행한다.
        pass
    await page.wait_for_timeout(600)
    await _stop_loading(page)


async def _login(page: Page, account) -> None:
    site_code, user_id, password, label = account
    password = config.require_credential(
        password,
        "OWNERCLAN_PASSWORD" if site_code == "ownerclan" else "FOWNERCLAN_PASSWORD",
    )
    print(f"PROGRESS: [{label}] 로그인 중...")
    page.set_default_timeout(12000)
    page.set_default_navigation_timeout(15000)
    await _goto(page, LOGIN_URL)
    await page.fill('input[name="id"]', user_id)
    await page.fill('input[name="passwd"]', password)
    try:
        await page.click('input[type="submit"]')
    except PlaywrightTimeoutError:
        pass
    await page.wait_for_timeout(800)
    await _stop_loading(page)


async def _search_product(page: Page, product_code: str, account):
    for attempt in range(2):
        await _goto(page, MANAGEMENT_URL)
        search_input = page.locator('input[name="search"]:visible').first
        if await search_input.count() == 1:
            break
        if attempt == 0:
            print("PROGRESS: [오너클랜] 로그인 세션 재확인...")
            await _login(page, account)
    else:
        raise RuntimeError(f"오너클랜 상품관리 화면에 접근하지 못했습니다: {page.url}")

    # 통합검색은 상품명 등에 같은 코드가 포함된 여러 상품을 반환할 수 있다.
    # 오너클랜의 모델명에는 인트라넷 G/F 코드가 정확히 저장되어 있으므로
    # 두 계정 모두 모델명으로 범위를 제한한 뒤 검색한다.
    await _select_product_name_search(page)
    await search_input.fill(product_code)
    await _click_product_search(page)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except PlaywrightTimeoutError:
        pass
    deadline = asyncio.get_running_loop().time() + 12
    matches = []
    visible_count = 0
    while True:
        matches, visible_count = await _find_product_result(page, product_code)
        if matches or asyncio.get_running_loop().time() >= deadline:
            break
        await page.wait_for_timeout(250)
    await _stop_loading(page)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(f"오너클랜 상품 검색 결과가 1건이 아닙니다: {product_code} ({len(matches)}건)")
    if visible_count == 0:
        raise ProductNotFound(product_code)
    raise RuntimeError(f"오너클랜 검색 결과에서 상품코드를 확인하지 못했습니다: {product_code}")


async def _open_editor(page: Page, edit_link) -> Page:
    async with page.expect_popup(timeout=15000) as popup_info:
        await edit_link.click()
    editor = await popup_info.value
    try:
        await editor.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    await _stop_loading(editor)
    await editor.locator("#btn_option").wait_for(state="visible", timeout=12000)
    editor.on("dialog", lambda dialog: asyncio.create_task(_accept_dialog(dialog)))
    return editor


async def _open_option_editor(editor: Page) -> Page:
    async with editor.expect_popup(timeout=15000) as popup_info:
        await editor.locator("#btn_option").click()
    option_page = await popup_info.value
    try:
        await option_page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        pass
    await _stop_loading(option_page)
    deadline = asyncio.get_running_loop().time() + 12
    while True:
        ready_fields = option_page.locator("select.opStatus:visible, .opValName1:visible")
        if await ready_fields.count():
            break
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError("오너클랜 옵션 편집 화면의 옵션 입력 행을 찾지 못했습니다.")
        await option_page.wait_for_timeout(250)
    option_page.on("dialog", lambda dialog: asyncio.create_task(_accept_dialog(dialog)))
    return option_page


async def _find_option_row(option_page: Page, option_name: str) -> tuple[int, list[str], str]:
    first_values = option_page.locator(".opValName1")
    second_values = option_page.locator(".opValName2")
    statuses = option_page.locator("select.opStatus")
    matches: list[tuple[int, list[str], str]] = []

    for index in range(await statuses.count()):
        values: list[str] = []
        if index < await first_values.count():
            values.append(await first_values.nth(index).input_value())
        if index < await second_values.count():
            values.append(await second_values.nth(index).input_value())
        if option_values_match(option_name, values):
            matches.append((index, values, await statuses.nth(index).input_value()))

    if len(matches) != 1:
        found = ["/".join(item[1]) for item in matches]
        raise RuntimeError(f"오너클랜 옵션을 한 건으로 특정하지 못했습니다: {option_name} (일치: {found})")
    return matches[0]


async def _verify_option_status(page: Page, product_code: str, option_name: str, wanted: str, account) -> list[str]:
    _, edit_link = await _search_product(page, product_code, account)
    editor = await _open_editor(page, edit_link)
    try:
        option_page = await _open_option_editor(editor)
        try:
            _, values, status = await _find_option_row(option_page, option_name)
            if status != wanted:
                raise RuntimeError(f"오너클랜 옵션 상태 저장을 확인하지 못했습니다: {'/'.join(values)}")
            return values
        finally:
            if not option_page.is_closed():
                await option_page.close()
    finally:
        if not editor.is_closed():
            await editor.close()


async def _wait_for_editor_option_status(editor: Page, option_name: str, wanted: str) -> None:
    payload = editor.locator("#optionsData")
    for _ in range(40):
        if await payload.count() == 1:
            raw_payload = await payload.input_value()
            if option_payload_has_status(raw_payload, option_name, wanted):
                return
        await editor.wait_for_timeout(250)
    raise RuntimeError(f"오너클랜 옵션 팝업 반영을 확인하지 못했습니다: {option_name}")


async def _submit_open_option_status(
    page: Page,
    editor: Page,
    option_page: Page,
    index: int,
    values: list[str],
    option_name: str,
    wanted: str,
    product_code: str,
) -> str:
    label = "/".join(values)
    print(f"PROGRESS: [오너클랜] {product_code} / {label} 옵션 상태 변경...")
    await option_page.locator("select.opStatus").nth(index).select_option(wanted)
    await option_page.locator('button[onclick*="setupOption"]').click()
    # setupOption은 팝업의 값을 부모 상품수정 창 #optionsData에 복사한다.
    # 다른 옵션 하나만 SOLDOUT이어도 통과하던 기존 검증 대신 대상 옵션을
    # 정확히 확인하고 나서 팝업을 닫고 상품 수정을 저장한다.
    await _wait_for_editor_option_status(editor, option_name, wanted)
    if not option_page.is_closed():
        await option_page.close()

    print(f"PROGRESS: [오너클랜] {product_code} 상품 수정 저장...")
    await editor.locator('a[href*="formSubmit(\'update\')"]').click()
    # 저장 확인/안내 다이얼로그와 서버 반영이 느린 상품이 있어 기존 2.5초
    # 고정 대기보다 충분히 기다린 뒤 별도 상품관리 화면에서 재검증한다.
    await page.wait_for_timeout(5000)
    return label


async def _apply_option_status(page: Page, product_code: str, option_name: str, wanted: str, account) -> str:
    _, edit_link = await _search_product(page, product_code, account)
    editor = await _open_editor(page, edit_link)
    try:
        option_page = await _open_option_editor(editor)
        try:
            index, values, _ = await _find_option_row(option_page, option_name)
            return await _submit_open_option_status(
                page, editor, option_page, index, values, option_name, wanted, product_code
            )
        finally:
            if not option_page.is_closed():
                await option_page.close()
    finally:
        if not editor.is_closed():
            await editor.close()


async def option_status(page: Page, product_code: str, option_name: str, account, preview: bool = False, restock: bool = False) -> dict[str, Any]:
    _, edit_link = await _search_product(page, product_code, account)
    editor = await _open_editor(page, edit_link)
    initial_error: Exception | None = None
    option_page: Page | None = None
    try:
        option_page = await _open_option_editor(editor)
        index, values, current_status = await _find_option_row(option_page, option_name)
        label = "/".join(values)
        wanted = "SELL" if restock else "SOLDOUT"
        if current_status == wanted:
            return {"success": True, "alreadyProcessed": True, "matchedOption": label}
        if preview:
            return {"success": True, "preview": True, "matchedOption": label, "currentStatus": current_status}
        try:
            await _submit_open_option_status(
                page, editor, option_page, index, values, option_name, wanted, product_code
            )
        except Exception as exc:
            initial_error = exc

    finally:
        if option_page is not None and not option_page.is_closed():
            await option_page.close()
        if not editor.is_closed():
            await editor.close()

    try:
        if initial_error is not None:
            raise initial_error
        verified_values = await _verify_option_status(page, product_code, option_name, wanted, account)
        return {"success": True, "matchedOption": "/".join(verified_values), "verified": True}
    except Exception:
        print(f"PROGRESS: [오너클랜] {product_code} 저장 검증 실패, 한 번 더 재시도합니다...")
        await page.wait_for_timeout(1500)
        await _apply_option_status(page, product_code, option_name, wanted, account)
        verified_values = await _verify_option_status(page, product_code, option_name, wanted, account)
        return {"success": True, "matchedOption": "/".join(verified_values), "verified": True}


async def product_status(page: Page, product_code: str, account, preview: bool = False, restock: bool = False) -> dict[str, Any]:
    row, _ = await _search_product(page, product_code, account)
    if restock and await row_has_remote_status(row, "단종"):
        site_code, _, _, site = account
        return discontinued_result(site, site_code, "product-restock", product_code)
    is_soldout = await row_has_remote_status(row, "품절")
    is_selling = await row_has_remote_status(row, "판매중")
    wanted = "판매중" if restock else "품절"
    if (restock and is_selling) or (not restock and is_soldout):
        return {"success": True, "alreadyProcessed": True, "verified": True, "currentStatus": wanted}
    if not (is_soldout or is_selling):
        raise RuntimeError(f"오너클랜 판매상태를 확인하지 못했습니다: {product_code}")
    if preview:
        return {"success": True, "preview": True, "currentStatus": "품절" if is_soldout else "판매중"}

    checkbox = row.locator('input[name="chkprcode"]')
    if await checkbox.count() != 1:
        raise RuntimeError(f"오너클랜 상품 선택 체크박스를 찾지 못했습니다: {product_code}")
    await checkbox.check()
    if restock:
        status_selects = page.locator("select:visible")
        status_select = None
        for index in range(await status_selects.count()):
            candidate = status_selects.nth(index)
            labels = await candidate.locator("option").all_text_contents()
            normalized = {label.strip() for label in labels}
            if {"판매중", "품절"}.issubset(normalized):
                status_select = candidate
        if status_select is not None:
            await status_select.select_option(label="판매중")
            await page.wait_for_timeout(2500)
        else:
            menu_button = page.locator("button:visible").filter(has_text="판매 상태 변경").first
            if await menu_button.count() != 1:
                raise RuntimeError(f"오너클랜 상품 재입고 판매상태 변경 메뉴를 찾지 못했습니다: {product_code}")
            await menu_button.click()
            sale_item = page.get_by_text("판매중", exact=True).last
            await sale_item.wait_for(state="visible", timeout=5000)
            await sale_item.click()
            await page.wait_for_timeout(2500)
    else:
        button = page.locator('[onclick*="temp_soldout"]:visible').first
        if await button.count() != 1:
            raise RuntimeError(f"오너클랜 상품 품절 버튼을 찾지 못했습니다: {product_code}")
        await button.click()
        await page.wait_for_timeout(2500)

    verified_row, _ = await _search_product(page, product_code, account)
    if restock and await row_has_remote_status(verified_row, "단종"):
        site_code, _, _, site = account
        return discontinued_result(site, site_code, "product-restock", product_code)
    if not await row_has_remote_status(verified_row, wanted):
        raise RuntimeError(f"오너클랜 상품 상태 저장을 확인하지 못했습니다: {product_code}")
    return {"success": True, "verified": True}


async def run(action: str, product_code: str, option_name: str | None = None, preview: bool = False, account_code: str = "ownerclan") -> dict[str, Any]:
    account = next((item for item in ACCOUNTS if item[0] == account_code), None)
    if account is None:
        raise ValueError(f"지원하지 않는 오너클랜 계정입니다: {account_code}")
    site_code, _, _, site = account
    async with async_playwright() as playwright:
        browser: Browser = await playwright.chromium.launch(headless=config.HEADLESS)
        context = await browser.new_context()
        page = await context.new_page()
        page.on("dialog", lambda dialog: asyncio.create_task(_accept_dialog(dialog)))
        try:
            await _login(page, account)
            if action.startswith("option-"):
                if not option_name:
                    raise ValueError("옵션 품절에는 옵션명이 필요합니다.")
                result = await option_status(page, product_code, option_name, account, preview=preview, restock=action.endswith("restock"))
            elif action.startswith("product-"):
                result = await product_status(page, product_code, account, preview=preview, restock=action.endswith("restock"))
            else:
                raise ValueError(f"지원하지 않는 품절 작업입니다: {action}")
            return {"site": site, "siteCode": site_code, "action": action, "productCode": product_code, **result}
        except ProductNotFound:
            return product_not_found(site, site_code, action, product_code)
        except Exception as exc:
            return failed(site, site_code, action, product_code, exc)
        finally:
            await browser.close()
