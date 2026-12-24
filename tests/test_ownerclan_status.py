import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from order_worker.sites import ownerclan_status

from order_worker.sites.ownerclan_status import (
    _goto,
    _click_product_search,
    _open_option_editor,
    _select_product_name_search,
    option_payload_has_status,
    option_values_match,
    row_has_status,
    discontinued_result,
)


def test_matches_single_color_to_color_size_option() -> None:
    assert option_values_match("그레이", ["그레이", "FREE"])


def test_matches_full_intranet_option_name() -> None:
    assert option_values_match("그레이/FREE", ["그레이", "FREE"])


def test_does_not_match_different_color() -> None:
    assert not option_values_match("그레이/FREE", ["블랙", "FREE"])


def test_payload_status_must_belong_to_target_option() -> None:
    raw = """{
        "optionList": [
            {"value1": "아이보리", "value2": "FREE", "status": "SOLDOUT"},
            {"value1": "베이지", "value2": "FREE", "status": "SELL"}
        ]
    }"""
    assert not option_payload_has_status(raw, "베이지/FREE", "SOLDOUT")
    assert option_payload_has_status(raw, "아이보리/FREE", "SOLDOUT")


def test_row_status_detects_discontinued_cell() -> None:
    assert row_has_status("G126280\n다목적 손목보호대\n단종\n8,800", "단종")


def test_row_status_does_not_match_status_word_inside_product_name() -> None:
    assert not row_has_status("G126280\n단종 방지 손목보호대\n판매중\n8,800", "단종")


def test_row_status_detects_labeled_status_cell() -> None:
    assert row_has_status("상품명\n판매 상태 : 단종\n8,800", "단종")


def test_row_status_detects_live_ownerclan_tab_separated_cells() -> None:
    for code in ("G126280", "F006893"):
        row_text = f"\t수정\t\tWCDF016\n\t\t{code}_손목보호대\n{code}_손목보호대\t단종\t\n미적용\n\t8,800"
        assert row_has_status(row_text, "단종")
        assert not row_has_status(row_text, "판매중")


def test_discontinued_product_returns_explicit_re_registration_result() -> None:
    result = discontinued_result("오너클랜", "ownerclan", "product-restock", "G126280")
    assert result["success"] is False
    assert result["currentStatus"] == "단종"
    assert result["message"] == "단종 · 재등록 필요"


def test_live_discontinued_row_does_not_report_already_selling() -> None:
    for site_code, code in (("ownerclan", "G126280"), ("Fownerclan", "F006893")):
        row = MagicMock()
        row.inner_text = AsyncMock(return_value=f"수정\t{code}\n{code}_손목보호대\t단종\t\n미적용")
        with patch.object(ownerclan_status, "_search_product", AsyncMock(return_value=(row, None))):
            result = asyncio.run(ownerclan_status.product_status(MagicMock(), code, (site_code, "", "", site_code), restock=True))
        assert result["success"] is False
        assert result["message"] == "단종 · 재등록 필요"
        assert not result.get("alreadyProcessed")
        row.locator.assert_not_called()


def test_unknown_status_cannot_be_reported_as_already_selling() -> None:
    with patch.object(ownerclan_status, "_search_product", AsyncMock(return_value=(MagicMock(), None))), patch.object(ownerclan_status, "row_has_remote_status", AsyncMock(return_value=False)):
        with pytest.raises(RuntimeError, match="판매상태를 확인하지 못했습니다"):
            asyncio.run(ownerclan_status.product_status(MagicMock(), "G126280", ("ownerclan", "", "", "오너클랜"), restock=True))


def test_ownerclan_search_uses_product_name_label() -> None:
    page = MagicMock()
    search_type = MagicMock()
    search_type.first = search_type
    search_type.wait_for = AsyncMock()
    options = MagicMock()
    options.evaluate_all = AsyncMock(
        return_value=[
            {"value": "all", "text": "통합검색"},
            {"value": "product-name-v2", "text": "상품명"},
        ]
    )
    search_type.locator.return_value = options
    search_type.select_option = AsyncMock()
    page.locator.return_value = search_type

    asyncio.run(_select_product_name_search(page))

    page.locator.assert_called_once_with('select[name="s_check"]:visible')
    search_type.wait_for.assert_awaited_once_with(state="visible", timeout=10000)
    search_type.select_option.assert_awaited_once_with("product-name-v2")


def test_ownerclan_navigation_does_not_wait_for_network_idle() -> None:
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_timeout = AsyncMock()
    page.evaluate = AsyncMock()

    asyncio.run(_goto(page, "https://ownerclan.example/products"))

    page.goto.assert_awaited_once_with(
        "https://ownerclan.example/products",
        wait_until="domcontentloaded",
        timeout=15000,
    )
    page.evaluate.assert_awaited_once_with("window.stop()")


def test_ownerclan_option_popup_is_not_stopped_before_rows_load() -> None:
    class PopupContext:
        value = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    option_page = MagicMock()
    option_page.wait_for_load_state = AsyncMock()
    option_page.locator.return_value.count = AsyncMock(return_value=1)
    option_page.on = MagicMock()
    option_page.evaluate = AsyncMock()
    context = PopupContext()
    context.value = AsyncMock(return_value=option_page)()

    editor = MagicMock()
    editor.expect_popup.return_value = context
    editor.locator.return_value.click = AsyncMock()

    result = asyncio.run(_open_option_editor(editor))

    assert result is option_page
    option_page.evaluate.assert_not_awaited()


def test_ownerclan_search_click_accepts_current_visible_search_button() -> None:
    class FakeControl:
        def __init__(self, label: str) -> None:
            self.label = label
            self.clicked = False

        async def inner_text(self) -> str:
            return self.label

        async def get_attribute(self, name: str) -> str:
            return ""

        async def click(self) -> None:
            self.clicked = True

    class FakeControls:
        def __init__(self) -> None:
            self.items = [FakeControl("초기화"), FakeControl("검색")]

        async def count(self) -> int:
            return len(self.items)

        def nth(self, index: int) -> FakeControl:
            return self.items[index]

    class FakePage:
        def __init__(self) -> None:
            self.controls = FakeControls()

        def locator(self, selector: str) -> FakeControls:
            assert selector == 'button:visible, input[type="button"]:visible, input[type="submit"]:visible'
            return self.controls

    page = FakePage()
    asyncio.run(_click_product_search(page))

    assert page.controls.items[0].clicked is False
    assert page.controls.items[1].clicked is True
