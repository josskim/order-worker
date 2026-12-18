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


def test_builds_product_image_url_using_existing_image_host_paths():
    assert unshipped_list._image_url("item.jpg", "image1", "P123") == "https://image.prahashop.shop/intra_product/P123/item.jpg"
    assert unshipped_list._image_url("detail.jpg", "image2", "P123") == "https://image.prahashop.shop/intra_image/P123/detail.jpg"
    assert unshipped_list._image_url("item.jpg", "other", "P123") is None
