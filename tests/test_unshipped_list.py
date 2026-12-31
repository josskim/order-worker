import asyncio
from datetime import datetime

import pytest

from order_worker.sites import unshipped_list


def test_unshipped_list_covers_eight_requested_channels():
    assert [code for code, _ in unshipped_list.CHANNELS] == [
        "special",
        "ownerclan",
        "Fownerclan",
        "onch3",
        "Fonch3",
        "domeggook",
        "Fdomeggook",
        "domegod",
    ]


@pytest.mark.parametrize(
    ("site", "login_url"),
    [
        ("ownerclan", "https://ownerclan.com/vender/login.php"),
        ("domeggook", "https://domeggook.com/ssl/member/mem_loginForm.php"),
    ],
)
def test_login_url_is_checked_after_protected_route_not_after_submit(monkeypatch, site, login_url):
    class Page:
        url = ""

    async def login(page, *_args, **_kwargs):
        page.url = login_url

    if site == "ownerclan":
        monkeypatch.setattr(unshipped_list.ownerclan_invoice, "login", login)
    elif site == "domeggook":
        monkeypatch.setattr(unshipped_list.domeggook_invoice, "login", login)
    else:
        monkeypatch.setattr(unshipped_list.specialoffer_invoice, "login", login)

    page = Page()
    asyncio.run(unshipped_list._login(page, site))

    assert asyncio.run(unshipped_list._is_login_page(page, site))


def test_specialoffer_login_rejects_staying_on_login_page(monkeypatch):
    class Locator:
        async def wait_for(self, **_kwargs):
            return None

        async def is_visible(self):
            return True

    class Page:
        url = unshipped_list.SPECIALOFFER_LOGIN_URL

        async def goto(self, _url, **_kwargs):
            return None

        async def wait_for_load_state(self, *_args, **_kwargs):
            return None

        def locator(self, _selector):
            return Locator()

        async def fill(self, _selector, _value):
            return None

        async def click(self, _selector, **_kwargs):
            return None

        async def wait_for_url(self, *_args, **_kwargs):
            raise unshipped_list.PlaywrightError("navigation timeout")

    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "USER_ID", "test-user")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "PASSWORD", "test-password")

    with pytest.raises(unshipped_list.ChannelLoginError, match="로그인 후 페이지 이동"):
        asyncio.run(unshipped_list._login(Page(), "special"))


def test_specialoffer_login_accepts_hidden_form_after_url_wait_timeout(monkeypatch):
    class Locator:
        @property
        def first(self):
            return self

        async def wait_for(self, **_kwargs):
            return None

        async def is_visible(self):
            return False

    class Page:
        url = unshipped_list.SPECIALOFFER_LOGIN_URL

        def __init__(self):
            self.navigations = []

        def locator(self, _selector):
            return Locator()

        async def goto(self, url, **_kwargs):
            self.navigations.append(url)
            self.url = url

        async def wait_for_load_state(self, *_args, **_kwargs):
            return None

        async def fill(self, _selector, _value):
            return None

        async def click(self, _selector, **_kwargs):
            return None

        async def wait_for_url(self, *_args, **_kwargs):
            raise unshipped_list.PlaywrightError("URL did not change")

    page = Page()
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "USER_ID", "test-user")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "PASSWORD", "test-password")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "close_popup", lambda *_args: asyncio.sleep(0))

    asyncio.run(unshipped_list._login(page, "special"))

    assert page.navigations == [unshipped_list.SPECIALOFFER_LOGIN_URL, unshipped_list.SPECIALOFFER_HOME_URL]


@pytest.mark.parametrize("url", ["about:blank", "https://example.org/bbs/login.php",
                                 unshipped_list.SPECIALOFFER_HOME_URL])
def test_specialoffer_timeout_requires_login_document(url, monkeypatch):
    async def timeout(*_args, **_kwargs):
        raise unshipped_list.PlaywrightTimeoutError("navigation")

    monkeypatch.setattr(unshipped_list.specialoffer, "goto_with_retry", timeout)
    page = type("Page", (), {"url": url, "wait_for_url": timeout})()
    with pytest.raises(unshipped_list.ChannelLoginError, match="이동 실패"):
        asyncio.run(unshipped_list._open_specialoffer_login(page))


@pytest.mark.parametrize("appears", [True, False])
def test_specialoffer_waits_for_late_form_after_final_timeout(appears):
    class Page:
        url = unshipped_list.SPECIALOFFER_LOGIN_URL
        attempts = 0

        async def goto(self, _url, **kwargs):
            self.attempts += 1
            assert kwargs == {"wait_until": "domcontentloaded", "timeout": 60000}
            raise unshipped_list.PlaywrightTimeoutError("navigation")

        async def wait_for_timeout(self, delay):
            assert delay == 1000

        def locator(self, selector):
            assert selector in ("#login_id", "#login_pw", "#login_fld > dl > dd:nth-child(5) > button")
            return self

        async def is_visible(self):
            return False

        async def wait_for(self, *, state, timeout):
            assert (state, timeout) == ("visible", 20000)
            if not appears:
                raise unshipped_list.PlaywrightTimeoutError("form")

    page = Page()
    if appears:
        asyncio.run(unshipped_list._open_specialoffer_login(page))
    else:
        with pytest.raises(unshipped_list.ChannelLoginError, match="로그인 화면"):
            asyncio.run(unshipped_list._open_specialoffer_login(page))
    assert page.attempts == 2


def test_specialoffer_login_reports_navigation_exception_type_only():
    class Page:
        def __init__(self):
            self.navigation_attempts = 0

        async def goto(self, _url, **_kwargs):
            self.navigation_attempts += 1
            raise unshipped_list.PlaywrightError("navigation failed")

        async def wait_for_timeout(self, _timeout):
            return None

    page = Page()
    with pytest.raises(unshipped_list.ChannelLoginError, match=r"로그인 페이지 이동 실패 \(Error\)"):
        asyncio.run(unshipped_list._login(page, "special"))

    assert page.navigation_attempts == unshipped_list.specialoffer.NAVIGATION_ATTEMPTS


def test_specialoffer_login_uses_order_collector_navigation_helper(monkeypatch):
    navigations = []

    async def goto_with_retry(page, url, **kwargs):
        assert kwargs == {}
        navigations.append((page, url))
        page.url = url

    class Locator:
        async def wait_for(self, **_kwargs):
            return None

        async def is_visible(self):
            return False

    class Page:
        def locator(self, _selector):
            return Locator()

        async def goto(self, url, **_kwargs):
            self.url = url

        async def fill(self, _selector, _value):
            return None

        async def click(self, _selector, **_kwargs):
            return None

        async def wait_for_load_state(self, *_args, **_kwargs):
            return None

        async def wait_for_timeout(self, _timeout):
            return None

        async def wait_for_url(self, *_args, **_kwargs):
            raise unshipped_list.PlaywrightError("URL did not change during this test")

    monkeypatch.setattr(unshipped_list.specialoffer, "goto_with_retry", goto_with_retry)
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "USER_ID", "test-user")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "PASSWORD", "test-password")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "close_popup", lambda *_args: asyncio.sleep(0))

    page = Page()
    asyncio.run(unshipped_list._login(page, "special"))

    assert navigations == [(page, unshipped_list.SPECIALOFFER_LOGIN_URL)]


def test_specialoffer_readonly_navigation_accepts_commit_when_domcontentloaded_times_out():
    class Page:
        calls = []

        async def goto(self, url, **kwargs):
            self.calls.append((url, kwargs))

        async def wait_for_load_state(self, *_args, **_kwargs):
            raise unshipped_list.PlaywrightError("DOMContentLoaded timeout")

    page = Page()
    asyncio.run(unshipped_list._goto_specialoffer_readonly(page, unshipped_list.SPECIALOFFER_LOGIN_URL))

    assert page.calls[0][1]["wait_until"] == "commit"


@pytest.mark.parametrize(
    ("site", "login_url"),
    [
        ("ownerclan", "https://ownerclan.com/vender/login.php"),
        ("Fownerclan", "https://ownerclan.com/vender/login.php"),
        ("onch3", "https://www.onch3.co.kr/login/login_web.php"),
        ("Fonch3", "https://www.onch3.co.kr/login/login_web.php"),
        ("domeggook", "https://domeggook.com/ssl/member/mem_loginForm.php"),
        ("Fdomeggook", "https://domeggook.com/ssl/member/mem_loginForm.php"),
        ("special", "https://specialoffer.kr/bbs/login.php"),
        ("domegod", "https://www.domesin.com/scm/login.html"),
    ],
)
def test_recognizes_login_redirect_for_each_channel(site, login_url):
    class Page:
        url = login_url

    assert asyncio.run(unshipped_list._is_login_page(Page(), site))


def test_open_reports_a_login_redirect_after_protected_route_navigation():
    class Page:
        url = ""

        async def goto(self, _url, **_kwargs):
            self.url = "https://ownerclan.com/vender/login.php"

    with pytest.raises(unshipped_list.ChannelLoginError, match="로그인 화면으로 되돌아왔습니다"):
        asyncio.run(unshipped_list._open(Page(), "https://ownerclan.com/vender/order_list.php", "ownerclan"))


def test_matches_order_number_from_order_number_columns():
    record = {
        "headers": ["주문번호", "상품명"],
        "cells": ["OC-123456", "재킷"],
    }
    order = {"order_num1": "OC-123456", "order_num2": "item-1"}

    assert unshipped_list._matches_order(record, order)


def test_matches_order_detail_number_when_channel_row_uses_it():
    record = {
        "headers": ["상품주문번호", "옵션"],
        "cells": ["item-2", "검정/M"],
    }
    order = {"order_num1": "OC-123456", "order_num2": "item-2"}

    assert unshipped_list._matches_order(record, order)


def test_does_not_match_order_number_as_a_substring_of_another_number():
    record = {"headers": ["주문번호"], "cells": ["991234567"]}
    order = {"order_num1": "123456", "order_num2": ""}

    assert not unshipped_list._matches_order(record, order)


def test_filters_rows_already_shipped_or_cancelled():
    shipped = {"headers": ["주문번호", "배송상태"], "cells": ["123456", "배송완료"]}
    cancelled = {"headers": ["주문번호", "상태"], "cells": ["123456", "주문취소"]}
    preparing = {"headers": ["주문번호", "배송상태"], "cells": ["123456", "배송준비"]}

    assert not unshipped_list._record_is_unshipped(shipped)
    assert not unshipped_list._record_is_unshipped(cancelled)
    assert unshipped_list._record_is_unshipped(preparing)


@pytest.mark.parametrize("site", ["ownerclan", "Fownerclan"])
@pytest.mark.parametrize("status", ["배송중", "배송완료"])
def test_ownerclan_filters_actual_shipping_status_values_without_relying_on_header(site, status):
    record = {
        "headers": ["주문번호", "상품명", "처리단계"],
        "cells": ["OC-123456", "재킷", status],
    }

    assert not unshipped_list._record_is_unshipped(record, site)


@pytest.mark.parametrize("site", ["ownerclan", "Fownerclan"])
@pytest.mark.parametrize("status,invoice,expected", [
    ("신규주문", "", True), ("배송준비", "", True), ("배송준비", "A1", False),
    ("", "", None), ("미확인", "", None), ("취소", "", False), ("반품", "", False),
    ("배송중", "", False), ("배송완료", "", False), ("결제완료", "", False),
])
def test_owner_pending_screen_and_export(site, status, invoice, expected):
    from io import BytesIO
    from openpyxl import Workbook

    headers = [""] * 27
    headers[0], headers[16], headers[20], headers[24], headers[26] = "주문상태", "주문번호", "배송일", "주문순번", "송장번호"
    cells = [""] * 27
    cells[0], cells[16], cells[26] = status, "123456", invoice
    screen = {"headers": headers, "cells": cells}
    assert unshipped_list._owner_pending(screen) is expected
    assert unshipped_list._record_is_unshipped(screen, site) == bool(expected)
    book = Workbook()
    book.active.append(headers)
    book.active.append(cells)
    data = BytesIO()
    book.save(data)
    data.seek(0)
    rows, unknown = unshipped_list._owner_export_rows(data)
    assert unknown == int(expected is None)
    assert bool(rows) == bool(expected)
    if rows:
        assert unshipped_list._record_is_unshipped(rows[0], site)


def test_ownerclan_matching_requires_an_exact_order_number_column_value():
    order = {"order_num1": "20261218123456", "order_num2": "item-123"}
    embedded_number = {
        "headers": ["주문일시", "상품명", "상태"],
        "cells": ["2026-12-18", "상품 20261218123456 세트", "배송준비"],
    }
    decorated_number = {
        "headers": ["주문번호", "상품명"],
        "cells": ["prefix-20261218123456-suffix", "상품"],
    }

    assert not unshipped_list._matches_order(embedded_number, order, "ownerclan")
    assert not unshipped_list._matches_order(decorated_number, order, "ownerclan")


def test_ownerclan_matching_normalizes_formatting_in_order_number_column():
    record = {"headers": ["주문코드", "상품명"], "cells": ["OC-123 456", "재킷"]}
    order = {"order_num1": "OC123456", "order_num2": ""}

    assert unshipped_list._matches_order(record, order, "Fownerclan")


def test_specialoffer_login_uses_collection_landing_flow_without_order_actions(monkeypatch):
    class Locator:
        async def wait_for(self, **_kwargs):
            return None

    class Page:
        url = ""

        async def goto(self, url, **_kwargs):
            navigations.append(url)
            self.url = url

        async def wait_for_load_state(self, *_args, **_kwargs):
            return None

        def locator(self, _selector):
            return Locator()

        async def fill(self, _selector, _value):
            return None

        async def click(self, _selector, **_kwargs):
            return None

        async def wait_for_url(self, predicate, **_kwargs):
            self.url = "https://specialoffer.kr/mypage/page.php?code=seller_main"
            assert predicate(self.url)

    page = Page()
    navigations = []
    popup_closes = []

    async def close_popup(_page):
        popup_closes.append(True)

    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "USER_ID", "test-user")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "PASSWORD", "test-password")
    monkeypatch.setattr(unshipped_list.specialoffer_invoice, "close_popup", close_popup)

    asyncio.run(unshipped_list._login(page, "special"))

    assert navigations == [
        unshipped_list.SPECIALOFFER_LOGIN_URL,
        unshipped_list.SPECIALOFFER_HOME_URL,
    ]
    assert popup_closes == [True]


def test_reads_channel_order_date_using_korea_time():
    record = {
        "headers": ["주문번호", "주문일시"],
        "cells": ["123456", "2026-12-18 09:35"],
    }

    assert unshipped_list._channel_order_date(record) == "2026-12-18T09:35:00+09:00"


def test_shipped_date_range_uses_yesterday_and_today_in_korea_time():
    reference_at = datetime.fromisoformat("2026-12-18T17:30:00+09:00")

    start_at, end_at = unshipped_list._shipped_date_range(reference_at)

    assert start_at.isoformat() == "2026-12-17T00:00:00+09:00"
    assert end_at.isoformat() == "2026-12-19T00:00:00+09:00"


def test_shipped_date_range_handles_utc_reference_across_korea_date_boundary():
    reference_at = datetime.fromisoformat("2026-12-17T16:30:00+00:00")

    start_at, end_at = unshipped_list._shipped_date_range(reference_at)

    assert start_at.isoformat() == "2026-12-17T00:00:00+09:00"
    assert end_at.isoformat() == "2026-12-19T00:00:00+09:00"


def test_builds_product_image_url_using_existing_image_host_paths():
    assert unshipped_list._image_url("item.jpg", "image1", "P123") == "https://image.prahashop.shop/intra_product/P123/item.jpg"
    assert unshipped_list._image_url("detail.jpg", "image2", "P123") == "https://image.prahashop.shop/intra_image/P123/detail.jpg"
    assert unshipped_list._image_url("item.jpg", "other", "P123") is None


def test_http_transport_loads_intranet_orders_through_worker_api(monkeypatch):
    order = {"id": 1, "site": "Fdomeggook", "order_num1": "order-1"}
    request = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "orders": [order]}

    def fake_post(url, *, headers, json, timeout):
        request.update({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return Response()

    monkeypatch.setattr(unshipped_list.config, "ORDER_WORKER_TRANSPORT", "http")
    monkeypatch.setattr(unshipped_list.config, "INTRANET_JOB_API_URL", "https://intranet.example/api/order-worker/jobs/worker")
    monkeypatch.setattr(unshipped_list.config, "ORDER_WORKER_RUN_HISTORY_TOKEN", "test-worker-token")
    monkeypatch.setattr(unshipped_list.requests, "post", fake_post)
    monkeypatch.setattr(unshipped_list, "connection", lambda **_: pytest.fail("HTTP transport must not open a direct database connection"))

    start_at = datetime.fromisoformat("2026-12-04T10:00:00+09:00")
    end_at = datetime.fromisoformat("2026-12-18T10:00:00+09:00")
    orders = unshipped_list._load_recent_delivered_orders(start_at, end_at)

    assert orders == [order]
    assert request["url"].endswith("/jobs/worker")
    assert request["headers"]["x-order-worker-token"] == "test-worker-token"
    assert request["json"] == {
        "action": "unshipped-orders",
        "start_at": "2026-12-04T10:00:00+09:00",
        "end_at": "2026-12-18T10:00:00+09:00",
    }


@pytest.mark.parametrize("retry", [False, True])
def test_internal_order_failure_does_not_stop_channel_queries(monkeypatch, retry):
    class Page:
        def on(self, *_args):
            pass

        def set_default_timeout(self, _timeout):
            return None

        def set_default_navigation_timeout(self, _timeout):
            return None

    class Context:
        async def new_page(self):
            return Page()

        async def close(self):
            return None

    class Browser:
        async def new_context(self, **_kwargs):
            return Context()

        async def close(self):
            return None

    class Chromium:
        async def launch(self, **_kwargs):
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(unshipped_list, "async_playwright", Playwright)
    monkeypatch.setattr(unshipped_list, "_now", lambda: datetime.fromisoformat("2026-12-18T17:30:00+09:00"))

    queried_period = {}

    def fail_internal_orders(start_at, end_at):
        queried_period.update(start_at=start_at, end_at=end_at)
        raise RuntimeError("internal query unavailable")

    visits = []

    async def login(_page, _site):
        visits.append(_site)
        if retry and _site == "special":
            raise unshipped_list.SpecialLoginConnectTimeout("timeout")

    async def deferred_login(_page, *, deferred):
        assert deferred
        visits.append("retry")

    monkeypatch.setattr(unshipped_list, "_login_specialoffer_readonly", deferred_login)

    async def query_site(_page, site):
        if site == "Fonch3":
            raise unshipped_list.ChannelQueryError("channel query unavailable")
        return [], False

    monkeypatch.setattr(unshipped_list, "_load_recent_delivered_orders", fail_internal_orders)
    monkeypatch.setattr(unshipped_list, "_login", login)
    monkeypatch.setattr(unshipped_list, "_query_site", query_site)

    progress = []
    result = asyncio.run(unshipped_list.run(on_progress=progress.append))
    assert visits == [s for s, _ in unshipped_list.CHANNELS] + (["retry"] if retry else [])
    if retry:
        assert progress[-2]["currentSite"] == unshipped_list.CHANNELS[0][1]
        assert result["summary"][0]["deferredRetry"]
        assert result["summary"][0]["success"]
    for payload in (progress[-1], result):
        traced = {item["siteCode"]: item["diagnostics"] for item in payload["summary"]
                  if "diagnostics" in item}
        assert set(traced) == {"ownerclan", "Fownerclan", "special"}
        for site, events in traced.items():
            assert events[-1] == f"[unshipped:{site}] final snapshot unavailable"

    assert len(result["summary"]) == len(unshipped_list.CHANNELS)
    assert sum(channel["success"] for channel in result["summary"]) == len(unshipped_list.CHANNELS) - 1
    assert next(row for row in result["summary"] if row["siteCode"] == "Fonch3")["error"] == "조회 실패"
    assert result["intranetQuerySuccess"] is False
    assert result["intranetQueryError"] == "인트라넷 주문 조회 실패"
    assert result["status"] == "partial"
    assert queried_period == {
        "start_at": datetime.fromisoformat("2026-12-17T00:00:00+09:00"),
        "end_at": datetime.fromisoformat("2026-12-19T00:00:00+09:00"),
    }
    assert result["shippedDateFrom"] == "2026-12-17"
    assert result["shippedDateTo"] == "2026-12-18"


@pytest.mark.parametrize("site", ["domeggook", "Fdomeggook"])
def test_domeggook_only_matches_pending_order_column(site):
    order = dict(id=1, site=site, order_num1="77874245", order_num2="77902481")
    records = [{"headers": ["주문번호", "상품번호"], "cells": [number, "77874245"]}
               for number in "77902481 77900195 77890927 77740464 77740393".split()]
    records.extend([
        {"cells": ["77874245"], "links": ["?order=77874245"]},
        {"headers": ["주문번호", "송장번호"], "cells": ["77874245", "257495358433"]},
        {"headers": ["주문번호", "발송상태"], "cells": ["77874245", "발송완료"]},
    ])
    assert not unshipped_list._matched_orders(site, records, [order])
    assert unshipped_list._matched_orders(site, records, [dict(order, order_num1="77902481")])


def test_ownerclan_query_timeout_is_sanitized(monkeypatch):
    async def timeout(*args):
        raise unshipped_list.PlaywrightTimeoutError("raw detail")

    monkeypatch.setattr(unshipped_list, "_open", timeout)
    with pytest.raises(unshipped_list.PublicQueryError) as exc:
        asyncio.run(unshipped_list._query_site(None, "ownerclan"))
    assert str(exc.value) == "주문목록 페이지 응답 대기 시간 초과"


def test_special_late_commit(monkeypatch):
    async def timeout(*args, **kwargs):
        raise unshipped_list.PlaywrightTimeoutError("navigation")

    class Page:
        url = "about:blank"
        goto = timeout

        async def wait_for_url(self, url, **kwargs):
            assert kwargs == {"wait_until": "commit", "timeout": 5000}
            self.url = url

        def locator(self, selector):
            return self

        async def wait_for(self, **kwargs):
            pass

    monkeypatch.setattr(unshipped_list.specialoffer, "goto_with_retry", timeout)
    asyncio.run(unshipped_list._open_specialoffer_login(Page()))


@pytest.mark.parametrize("site", ["ownerclan", "Fownerclan", "special"])
def test_pending_list_retries_and_requires_stable_empty(site, monkeypatch):
    class Page:
        visits = polls = 0

        async def goto(self, url, **kwargs):
            self.visits += 1
            self.url = url

        async def wait_for_timeout(self, delay):
            assert delay == 500

    async def extract(page, *, mode):
        assert mode == site
        page.polls += 1
        return {"rows": [], "hasOrderTable": True, "emptyMessage": page.polls >= 31}

    monkeypatch.setattr(unshipped_list, "_extract_page", extract)
    page = Page()
    result = asyncio.run(unshipped_list._open(page, "https://example.org/list", site))
    assert result["emptyMessage"] and (page.visits, page.polls) == (2, 33)


def test_owner_header_without_rows_is_not_a_missing_header(monkeypatch):
    class Page:
        async def goto(self, url, **kwargs):
            self.url = url

        async def wait_for_timeout(self, delay):
            pass

    async def extract(page, mode):
        return {"rows": [], "hasOrderTable": True, "emptyMessage": False}

    monkeypatch.setattr(unshipped_list, "_extract_page", extract)
    with pytest.raises(unshipped_list.PublicQueryError, match="주문번호 열 확인"):
        asyncio.run(unshipped_list._query_site(Page(), "Fownerclan"))


def test_document_diagnostics_are_structural(capsys):
    from playwright.async_api import async_playwright

    async def check():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            unshipped_list._trace_documents(page, "Fownerclan")
            await page.route("**/*", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body="""<title>주문관리 | PRIVATE</title><b class="on">발송처리</b>
                <table><tr><th>주문번호</th><th>PRIVATE</th></tr>
                <tr><td>PRIVATE</td></tr></table><iframe srcdoc="PRIVATE"></iframe>"""))
            await page.goto("https://ownerclan.com/vender/order_list.php?q=PRIVATE")
            await unshipped_list._snapshot(page, "Fownerclan", "final")
            assert page.unshipped_diagnostics == capsys.readouterr().out.splitlines()
            await browser.close()
            return page.unshipped_diagnostics

    output = "\n".join(asyncio.run(check()))
    assert "PRIVATE" not in output
    for value in ("request /vender/order_list.php", "response", "commit", "frames=2",
                  "parent=0", "주문번호", "발송처리", "주문관리", "'rows': 2"):
        assert value in output


def test_pending_list_browser_fixture():
    from playwright.async_api import async_playwright
    from pathlib import Path

    async def check():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("local Chromium unavailable")
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            await page.set_content("""<table><tr><td>검색</td><td>10건</td></tr></table>
                <iframe srcdoc="데이터가 없습니다"></iframe>""")
            initial = await unshipped_list._extract_page(page, mode="Fownerclan")
            assert not initial["rows"] and not initial["emptyMessage"]
            await page.frames[1].set_content("""<table><tr><th colspan="2">목록</th></tr>
                <tr><td>주문번호</td><td>상태</td></tr>
                <tr><td>123456</td><td>준비중</td></tr></table>""")
            loaded = await unshipped_list._extract_page(page, mode="Fownerclan")
            assert [r["cells"] for r in loaded["rows"]] == [["123456", "준비중"]]
            await page.set_content("""<table><tr><td><input name="chk[]"></td><td>123456</td></tr></table>""")
            special = await unshipped_list._extract_page(page, mode="special")
            assert len(special["rows"]) == 1
            await page.set_content("""<form id="forderlist"><table>
                <thead><tr><th>주문번호</th><th>주문상품</th></tr></thead>
                <tbody><tr><td colspan="2">자료가 없습니다.</td></tr></tbody>
                </table></form>""")
            empty = await unshipped_list._extract_page(page, mode="special")
            assert empty["hasOrderTable"] and empty["emptyMessage"] and not empty["rows"]
            await page.route("https://ownerclan.com/**", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body="""<img src="btn_orderexceldown.gif"><table>
                  <tr><td><a href="?order_no=123456">123456</a></td><td>배송준비</td></tr>
                  <tr><td><a href="?product_id=654321">654321</a></td><td>상태</td></tr>
                </table>"""))
            await page.goto("https://ownerclan.com/vender/order_list.php")
            linked = await unshipped_list._extract_page(page, mode="Fownerclan")
            assert linked["hasOrderTable"] and len(linked["rows"]) == 1
            assert unshipped_list._matches_order(linked["rows"][0], {"order_num1": "123456"}, "Fownerclan")
            await page.set_content("<table>" + "<tr><td>상태</td></tr>" * 7 +
                                   '<tr><td><img alt="주문번호"></td><td>상태</td></tr>'
                                   '<tr><td>123456</td><td>준비중</td></tr></table>')
            image = await unshipped_list._extract_page(page, mode="Fownerclan")
            assert image["hasOrderTable"] and len(image["rows"]) == 1
            await browser.close()

    asyncio.run(check())


def test_owner_export_requires_schema_and_skips_shipped():
    from io import BytesIO
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    def read():
        data = BytesIO()
        book.save(data)
        return unshipped_list._owner_export_rows(data)

    with pytest.raises(ValueError):
        read()
    sheet["Q1"], sheet["U1"], sheet["Y1"], sheet["AA1"] = "주문번호", "배송일", "주문순번", "송장번호"
    assert read() == ([], 0)
    sheet["Q2"], sheet["Y2"] = "00123456", "12345678"
    sheet["Q3"], sheet["AA3"] = "333333", "1234"
    sheet["Q4"], sheet["U4"] = "444444", "2026-12-20"
    assert read() == ([], 1)
    sheet["B1"] = "상태"
    sheet["B2"] = sheet["B3"] = sheet["B4"] = "배송준비"
    assert [r["cells"] for r in read()[0]] == [["00123456", "12345678", "배송준비"]]
    sheet["Y5"] = "555555"
    with pytest.raises(ValueError):
        read()


def test_special_first_limits_unreachable_login_to_two_gets():
    from unittest.mock import AsyncMock

    assert unshipped_list.CHANNELS[0][0] == "special"
    page = AsyncMock()
    page.url = "about:blank"
    page.goto.side_effect = unshipped_list.PlaywrightTimeoutError("timeout")
    page.wait_for_url.side_effect = unshipped_list.PlaywrightTimeoutError("timeout")
    with pytest.raises(unshipped_list.SpecialLoginConnectTimeout, match="TimeoutError"):
        asyncio.run(unshipped_list._login_specialoffer_readonly(page))
    assert page.goto.await_count == 2
    page.wait_for_timeout.assert_awaited_once_with(1000)
    page.route.assert_not_awaited()
    page.fill.assert_not_awaited()
    page.click.assert_not_awaited()


def test_special_browser_connect_timeout_is_sanitized():
    from unittest.mock import AsyncMock

    page = AsyncMock()
    page.url = "about:blank"
    page.goto.side_effect = unshipped_list.PlaywrightError("ERR_CONNECTION_TIMED_OUT private-detail")
    with pytest.raises(unshipped_list.SpecialLoginConnectTimeout, match="ERR_CONNECTION_TIMED_OUT") as error:
        asyncio.run(unshipped_list._login_specialoffer_readonly(page, deferred=True))
    assert page.goto.await_count == 1
    assert "private-detail" not in str(error.value)
    page.click.assert_not_awaited()
