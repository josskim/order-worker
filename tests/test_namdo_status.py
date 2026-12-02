import asyncio

import pytest

from order_worker.sites import namdo_status
from order_worker.sites.status_utils import ProductNotFound, option_matches


def test_namdo_option_matches_intranet_spacing_and_remote_case() -> None:
    assert option_matches("베이지 / FREE", "베이지/Free")


def test_namdo_option_rejects_another_color() -> None:
    assert not option_matches("베이지 / FREE", "아이보리/Free")


class _FakeRow:
    def __init__(self, label: str) -> None:
        self.label = label

    def locator(self, selector: str):
        assert selector == ".product-name-cell"
        return _FakeName(self.label)


class _FakeName:
    def __init__(self, label: str) -> None:
        self.label = label

    async def count(self) -> int:
        return 1

    @property
    def first(self):
        return self

    async def inner_text(self) -> str:
        return self.label


class _FakeRows:
    def __init__(self, batches: list[list[_FakeRow]]) -> None:
        self.batches = batches
        self.batch_index = 0
        self.current: list[_FakeRow] = []

    def filter(self, **_kwargs):
        return self

    async def count(self) -> int:
        self.current = self.batches[min(self.batch_index, len(self.batches) - 1)]
        self.batch_index += 1
        return len(self.current)

    def nth(self, index: int) -> _FakeRow:
        return self.current[index]


class _FakePage:
    def __init__(self, batches: list[list[_FakeRow]]) -> None:
        self.rows = _FakeRows(batches)
        self.waits = 0

    def locator(self, selector: str):
        assert selector == "tbody tr"
        return self.rows

    async def wait_for_timeout(self, _milliseconds: int) -> None:
        self.waits += 1


def test_namdo_search_retries_until_async_result_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = _FakeRow("G127155_상품명")
    page = _FakePage([[], [], [expected]])

    row = asyncio.run(namdo_status._find_exact_product_row(page, "G127155"))

    assert row is expected
    assert page.waits == 2


def test_namdo_search_reports_not_found_after_retry_window(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakePage([[]])
    monkeypatch.setattr(namdo_status, "SEARCH_RESULT_TIMEOUT_MS", 1)

    with pytest.raises(ProductNotFound):
        asyncio.run(namdo_status._find_exact_product_row(page, "G127155"))
