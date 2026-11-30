from order_worker.sites.onchannel_registration import ONCHANNEL_SHIPPING_LEAD_TIME


def test_onchannel_shipping_lead_time_is_fixed_policy() -> None:
    assert ONCHANNEL_SHIPPING_LEAD_TIME == "평균1~2일 / 주문폭주,리오더시 개별출고일정 안내"
