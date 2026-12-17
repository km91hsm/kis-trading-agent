from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from trader.kernel.broker import tr_ids
from trader.kernel.broker.broker import KisBroker

from .conftest import load, make_account

PAPER = "https://openapivts.koreainvestment.com:29443"


def test_ccld_tr_ids_registered():
    assert tr_ids.tr_id("DOM_CCLD", "paper") == "VTTC0081R"
    assert tr_ids.tr_id("OVS_CCLD_US", "real") == "TTTS3035R"
    assert tr_ids.path("DOM_CCLD").endswith("inquire-daily-ccld")


def test_get_fills_kr_params_and_parse(paper_client, respx_mock):
    route = respx_mock.get(PAPER + "/uapi/domestic-stock/v1/trading/inquire-daily-ccld").mock(
        return_value=httpx.Response(200, json=load("ccld_kr.json"))
    )
    broker = KisBroker(make_account("paper-main", "paper"), paper_client)
    fills = broker.get_fills("KR", date(2026, 10, 9))
    p = route.calls[0].request.url.params
    assert p["INQR_STRT_DT"] == "20261009" and p["INQR_END_DT"] == "20261009"
    assert p["CCLD_DVSN"] == "01" and p["SLL_BUY_DVSN_CD"] == "00"
    assert route.calls[0].request.headers["tr_id"] == "VTTC0081R"
    assert len(fills) == 1  # 체결수량 0 제외
    f = fills[0]
    assert f.order_no == "0000117057" and f.ticker == "005930" and f.side == "BUY"
    assert f.qty == 3 and f.price == Decimal("70900") and f.market == "KR"
    assert f.filled_at == datetime(2026, 10, 9, 1, 5, 12, tzinfo=UTC)  # 10:05:12 KST


def test_get_fills_us_parse(paper_client, respx_mock):
    route = respx_mock.get(PAPER + "/uapi/overseas-stock/v1/trading/inquire-ccnl").mock(
        return_value=httpx.Response(200, json=load("ccld_us.json"))
    )
    broker = KisBroker(make_account("paper-main", "paper", ["KR", "US"]), paper_client)
    fills = broker.get_fills("US", date(2026, 10, 8))
    p = route.calls[0].request.url.params
    assert p["ORD_STRT_DT"] == "20261008" and p["OVRS_EXCG_CD"] == ""
    assert p["PDNO"] == "" and route.call_count == 1
    assert len(fills) == 1 and fills[0].ticker == "AAPL" and fills[0].price == Decimal("200.4500")
    assert fills[0].filled_at == datetime(2026, 10, 8, 13, 31, 1, tzinfo=UTC)  # 09:31:01 ET


def test_get_orders_kr_lists_unfilled_orders_too(paper_client, respx_mock):
    """당일 주문 전체(미체결 포함) — 응답을 못 받은 주문이 접수됐는지 확정하는 데 쓴다."""
    route = respx_mock.get(PAPER + "/uapi/domestic-stock/v1/trading/inquire-daily-ccld").mock(
        return_value=httpx.Response(200, json=load("ccld_kr.json"))
    )
    broker = KisBroker(make_account("paper-main", "paper"), paper_client)
    seen = broker.get_orders("KR", date(2026, 10, 9))
    assert route.calls[0].request.url.params["CCLD_DVSN"] == "00"  # 전체(체결 + 미체결)
    assert [(o.order_no, o.ticker, o.side, o.qty, o.filled_qty) for o in seen] == [
        ("0000117057", "005930", "BUY", 3, 3),
        ("0000117058", "000660", "SELL", 2, 0),
    ]


def test_get_orders_us_lists_unfilled_orders_too(paper_client, respx_mock):
    respx_mock.get(PAPER + "/uapi/overseas-stock/v1/trading/inquire-ccnl").mock(
        return_value=httpx.Response(200, json=load("ccld_us.json"))
    )
    broker = KisBroker(make_account("paper-main", "paper", ["KR", "US"]), paper_client)
    seen = broker.get_orders("US", date(2026, 10, 8))
    assert [(o.order_no, o.ticker, o.side, o.qty, o.filled_qty) for o in seen] == [
        ("0030038931", "AAPL", "BUY", 1, 1),
        ("0030038932", "MSFT", "SELL", 1, 0),
    ]


@pytest.mark.parametrize("method", ["get_fills", "get_orders"])
def test_paper_all_exchange_query_keeps_only_us_rows(paper_client, respx_mock, method):
    payload = load("ccld_us.json")
    base = payload["output"][0]
    payload["output"].extend(
        dict(base, odno=str(i), pdno=ticker, ovrs_excg_cd=exchange)
        for i, (ticker, exchange) in enumerate(
            [("SYN-N", "NYSE"), ("SYN-A", "AMEX"), ("OTHER", "SEHK")]
        )
    )
    route = respx_mock.get(paper_client.base_url + tr_ids.path("OVS_CCLD_US"))
    route.mock(return_value=httpx.Response(200, json=payload))
    broker = KisBroker(make_account("example", "paper", ["US"]), paper_client)
    items = getattr(broker, method)("US", date(2026, 10, 8))
    tickers = {item.ticker for item in items}
    assert {"SYN-N", "SYN-A"} <= tickers and "OTHER" not in tickers
    assert [c.request.url.params["OVRS_EXCG_CD"] for c in route.calls] == [""]


@pytest.mark.parametrize("exchange", ["", "UNRECOGNIZED"])
def test_paper_order_query_with_unidentifiable_market_fails(paper_client, respx_mock, exchange):
    from trader.kernel.broker.errors import KisApiError

    data = load("ccld_us.json")
    data["output"][0]["ovrs_excg_cd"] = exchange
    respx_mock.get(paper_client.base_url + tr_ids.path("OVS_CCLD_US")).mock(
        return_value=httpx.Response(200, json=data)
    )
    broker = KisBroker(make_account("example", "paper", ["US"]), paper_client)
    with pytest.raises(KisApiError, match="INCOMPLETE"):
        broker.get_orders("US", date(2026, 10, 8))


def test_real_us_fills_keep_existing_request_parameters(real_client, respx_mock):
    route = respx_mock.get(real_client.base_url + tr_ids.path("OVS_CCLD_US"))
    route.mock(return_value=httpx.Response(200, json=load("ccld_us.json")))
    broker = KisBroker(make_account("example", "real", ["US"]), real_client)
    broker.get_fills("US", date(2026, 10, 8))
    assert [c.request.url.params["PDNO"] for c in route.calls] == ["", "", ""]
    assert [c.request.url.params["OVRS_EXCG_CD"] for c in route.calls] == ["NASD", "NYSE", "AMEX"]


def test_us_fills_fail_if_final_page_is_missing(paper_client, respx_mock):
    from trader.kernel.broker.errors import KisApiError

    route = respx_mock.get(paper_client.base_url + tr_ids.path("OVS_CCLD_US"))
    route.mock(
        return_value=httpx.Response(200, headers={"tr_cont": "M"}, json=load("ccld_us.json"))
    )
    broker = KisBroker(make_account("example", "paper", ["US"]), paper_client)
    with pytest.raises(KisApiError, match="INCOMPLETE"):
        broker.get_fills("US", date(2026, 10, 8))


@pytest.mark.parametrize("method", ["get_fills", "get_orders"])
@pytest.mark.parametrize(
    "field, value",
    [
        ("odno", None),
        ("pdno", " "),
        ("ft_ccld_qty", None),
        ("ft_ccld_qty", "NaN"),
        ("ft_ccld_qty", "-3"),
        ("ft_ccld_qty", "0.5"),
        ("ft_ord_qty", ""),
        ("sll_buy_dvsn_cd", None),
        ("sll_buy_dvsn_cd", ""),
        ("sll_buy_dvsn_cd", "00"),
        ("sll_buy_dvsn_cd", " 01 "),
        ("sll_buy_dvsn_cd", 2),
    ],
)
def test_paper_us_order_requires_identity_quantities_and_side(
    paper_client, respx_mock, method, field, value
):
    from trader.kernel.broker.errors import KisApiError

    payload = load("ccld_us.json")
    payload["output"][0][field] = value
    route = respx_mock.get(paper_client.base_url + tr_ids.path("OVS_CCLD_US"))
    route.mock(return_value=httpx.Response(200, json=payload))
    broker = KisBroker(make_account("example", "paper", ["US"]), paper_client)
    with pytest.raises(KisApiError) as exc:
        getattr(broker, method)("US", date(2026, 10, 8))
    assert (exc.value.msg_cd, exc.value.tr_id) == ("INCOMPLETE", "VTTS3035R")


def test_paper_us_unfilled_row_and_empty_stub_are_valid(paper_client, respx_mock):
    payload = load("ccld_us.json")
    unfilled = dict(payload["output"][1], ft_ccld_qty=0, ft_ord_qty="1.0000")
    payload["output"] = [{}, unfilled]
    route = respx_mock.get(paper_client.base_url + tr_ids.path("OVS_CCLD_US"))
    route.mock(return_value=httpx.Response(200, json=payload))
    broker = KisBroker(make_account("example", "paper", ["US"]), paper_client)
    assert broker.get_fills("US", date(2026, 10, 8)) == []
    (seen,) = broker.get_orders("US", date(2026, 10, 8))
    assert seen.qty == 1 and seen.filled_qty == 0
