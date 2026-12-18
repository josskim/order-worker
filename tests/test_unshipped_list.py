import asyncio
from datetime import datetime

import pytest

from order_worker.sites import unshipped_list


def test_unshipped_list_covers_eight_requested_channels():
    assert [code for code, _ in unshipped_list.CHANNELS] == [
        "ownerclan",
        "Fownerclan",
        "onch3",
        "Fonch3",
        "domeggook",
        "Fdomeggook",
        "special",
        "domegod",
    ]


@pytest.mark.parametrize(
    ("site", "login_url"),
    [
        ("ownerclan", "https://ownerclan.com/vender/login.php"),
        ("domeggook", "https://domeggook.com/ssl/member/mem_loginForm.php"),
        ("special", "https://specialoffer.kr/bbs/login.php"),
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


def test_internal_order_failure_does_not_stop_channel_queries(monkeypatch):
    class Page:
        def set_default_timeout(self, _timeout):
            return None

    class Context:
        async def new_page(self):
            return Page()

        async def close(self):
            return None

    class Browser:
        async def new_context(self):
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

    async def login(_page, _site):
        return None

    async def query_site(_page, site):
        if site == "Fonch3":
            raise unshipped_list.ChannelQueryError("channel query unavailable")
        return [], False

    monkeypatch.setattr(unshipped_list, "_load_recent_delivered_orders", fail_internal_orders)
    monkeypatch.setattr(unshipped_list, "_login", login)
    monkeypatch.setattr(unshipped_list, "_query_site", query_site)

    result = asyncio.run(unshipped_list.run())

    assert len(result["summary"]) == len(unshipped_list.CHANNELS)
    assert sum(channel["success"] for channel in result["summary"]) == len(unshipped_list.CHANNELS) - 1
    assert result["summary"][3]["error"] == "조회 실패"
    assert result["intranetQuerySuccess"] is False
    assert result["intranetQueryError"] == "인트라넷 주문 조회 실패"
    assert result["status"] == "partial"
    assert queried_period == {
        "start_at": datetime.fromisoformat("2026-12-17T00:00:00+09:00"),
        "end_at": datetime.fromisoformat("2026-12-19T00:00:00+09:00"),
    }
    assert result["shippedDateFrom"] == "2026-12-17"
    assert result["shippedDateTo"] == "2026-12-18"
