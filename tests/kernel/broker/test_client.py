import httpx
import pytest
import respx

from trader.kernel.broker.client import RATE_WINDOW_S, RateLimiter
from trader.kernel.broker.errors import KisApiError

REAL = "https://openapi.koreainvestment.com:9443"
PAPER = "https://openapivts.koreainvestment.com:29443"
PRICE = "/uapi/domestic-stock/v1/quotations/inquire-price"


def ok(output: dict) -> httpx.Response:
    return httpx.Response(
        200, json={"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상", "output": output}
    )


def test_headers_include_tr_id(real_client, respx_mock):
    route = respx_mock.get(REAL + PRICE).mock(return_value=ok({"stck_prpr": "71500"}))
    data = real_client.get(PRICE, "DOM_PRICE", {"FID_INPUT_ISCD": "005930"})
    assert data["output"]["stck_prpr"] == "71500"
    h = route.calls[0].request.headers
    assert h["tr_id"] == "FHKST01010100" and h["authorization"] == "Bearer tok"
    assert h["appkey"] == "key" and h["custtype"] == "P"
    assert route.calls[0].request.url.params["FID_INPUT_ISCD"] == "005930"


def test_paper_uses_paper_domain_and_tr_id(paper_client, respx_mock):
    route = respx_mock.get(PAPER + "/uapi/domestic-stock/v1/trading/inquire-balance").mock(
        return_value=ok({})
    )
    paper_client.get("/uapi/domestic-stock/v1/trading/inquire-balance", "DOM_BALANCE", {})
    assert route.calls[0].request.headers["tr_id"] == "VTTC8434R"


def test_business_error_and_http_error(real_client, respx_mock):
    respx_mock.get(REAL + PRICE).mock(
        side_effect=[
            httpx.Response(200, json={"rt_cd": "1", "msg_cd": "OPSQ0001", "msg1": "없는 종목"}),
            httpx.Response(500, text="oops"),
        ]
    )
    with pytest.raises(KisApiError) as e1:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert (e1.value.msg_cd, e1.value.tr_id) == ("OPSQ0001", "FHKST01010100")
    with pytest.raises(KisApiError) as e2:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e2.value.msg_cd == "HTTP500" and "secret" not in str(e2.value)


def test_invalid_json(real_client, respx_mock):
    respx_mock.get(REAL + PRICE).mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "INVALID_JSON"


def test_network_error(real_client, respx_mock):
    respx_mock.get(REAL + PRICE).mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "NETWORK"


def test_egw00201_retry_once(real_client, respx_mock, monkeypatch):
    slept = []
    monkeypatch.setattr(real_client, "_sleep", lambda s: slept.append(s))
    route = respx_mock.get(REAL + PRICE).mock(
        side_effect=[
            httpx.Response(
                200, json={"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수 초과"}
            ),
            ok({"stck_prpr": "1"}),
        ]
    )
    assert real_client.get(PRICE, "DOM_PRICE", {})["output"]["stck_prpr"] == "1"
    assert route.call_count == 2 and slept == [0.5]


def test_egw00215_ledger_rate_limit_retries_like_egw00201(real_client, respx_mock, monkeypatch):
    """원장 초당 한도(EGW00215)는 일시적이므로 잔고 조회가 바로 실패하지 않고 물러나 재시도한다."""
    slept = []
    monkeypatch.setattr(real_client, "_sleep", lambda s: slept.append(s))
    limited = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "초과"})
    route = respx_mock.get(REAL + PRICE).mock(
        side_effect=[limited, limited, ok({"stck_prpr": "1"})]
    )
    assert real_client.get(PRICE, "DOM_PRICE", {})["output"]["stck_prpr"] == "1"
    assert route.call_count == 3 and slept == [0.5, 1.0]


def test_egw00215_raises_after_retry_limit(real_client, respx_mock, monkeypatch):
    monkeypatch.setattr(real_client, "_sleep", lambda s: None)
    limited = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "초과"})
    route = respx_mock.get(REAL + PRICE).mock(return_value=limited)
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "EGW00215" and route.call_count == 4


def test_egw00201_as_http500_retries_once(paper_client, respx_mock, monkeypatch):
    """실기 확인: KIS 는 초당 한도 초과를 HTTP 500 + JSON 본문으로도 돌려준다."""
    slept = []
    monkeypatch.setattr(paper_client, "_sleep", lambda s: slept.append(s))
    url = PAPER + "/uapi/domestic-stock/v1/trading/inquire-balance"
    route = respx_mock.get(url).mock(
        side_effect=[
            httpx.Response(
                500,
                json={
                    "rt_cd": "1",
                    "msg1": "초당 거래건수를 초과하였습니다.",
                    "msg_cd": "EGW00201",
                },
            ),
            ok({"x": "1"}),
        ]
    )
    data = paper_client.get("/uapi/domestic-stock/v1/trading/inquire-balance", "DOM_BALANCE", {})
    assert data["output"]["x"] == "1" and route.call_count == 2 and slept == [0.5]


def test_http500_with_kis_code_keeps_code(real_client, respx_mock, monkeypatch):
    """HTTP≠200 이라도 KIS 본문의 msg_cd 를 유지한다. EGW00201 이 재시도 상한(3회)을 넘겨 계속되면
    그 코드로 끝난다."""
    monkeypatch.setattr(real_client, "_sleep", lambda s: None)
    limited = httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초과"})
    respx_mock.get(REAL + PRICE).mock(side_effect=[limited, limited, limited, limited])
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "EGW00201"


def test_token_error_invalidates_and_retries(real_client, respx_mock, monkeypatch):
    """만료 토큰(EGW00123)이면 캐시를 지우고 재발급 후 1회 재시도한다 (리뷰 Important 3)."""
    invalidated = []
    monkeypatch.setattr(real_client._auth, "invalidate", lambda: invalidated.append(1))
    route = respx_mock.get(REAL + PRICE).mock(
        side_effect=[
            httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "만료"}),
            ok({"stck_prpr": "1"}),
        ]
    )
    assert real_client.get(PRICE, "DOM_PRICE", {})["output"]["stck_prpr"] == "1"
    assert invalidated == [1] and route.call_count == 2


def test_missing_rt_cd_is_invalid(real_client, respx_mock):
    respx_mock.get(REAL + PRICE).mock(
        return_value=httpx.Response(200, json={"error_code": "EGW00103", "error_description": "x"})
    )
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "EGW00103"


def test_post_sends_json_body(paper_client, respx_mock):
    route = respx_mock.post(PAPER + "/uapi/domestic-stock/v1/trading/order-cash").mock(
        return_value=ok({"ODNO": "1"})
    )
    paper_client.post(
        "/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {"PDNO": "005930"}
    )
    assert route.calls[0].request.headers["tr_id"] == "VTTC0012U"
    assert b'"PDNO"' in route.calls[0].request.content


def test_rate_limit_spacing():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    rl = RateLimiter(20, clock=lambda: now[0], sleep=sleep)
    for _ in range(21):
        rl.acquire()
    assert slept and min(slept) > 0  # 21번째 호출은 1초 창을 넘길 때까지 대기
    assert now[0] >= 1.0 - 1e-6


@respx.mock
def test_paper_client_rejects_unsupported_tr(paper_client):
    with pytest.raises(KisApiError) as e:
        paper_client.get("/x", "HOLIDAY", {})
    assert e.value.msg_cd == "UNSUPPORTED"


def test_timeout_after_send_is_unknown_response_not_network(real_client, respx_mock):
    """요청이 나간 뒤 응답을 못 받은 경우(ReadTimeout)는 주문이 살아 있을 수 있어
    '보내지도 못한' ConnectError(NETWORK)와 구분한다."""
    respx_mock.post(REAL + "/uapi/domestic-stock/v1/trading/order-cash").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.ConnectError("down")]
    )
    with pytest.raises(KisApiError) as e1:
        real_client.post("/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {})
    assert e1.value.msg_cd == "NETWORK_UNKNOWN"
    with pytest.raises(KisApiError) as e2:
        real_client.post("/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {})
    assert e2.value.msg_cd == "NETWORK"


def test_egw00201_backs_off_up_to_three_times(real_client, respx_mock, monkeypatch):
    """백필(실전 20/s)에서 한 번 재시도로는 모자라 종목이 통째로 빠졌다(실기 10-20: 034730·AMZN).
    0.5 → 1.0 → 2.0 초로 최대 3회 물러난 뒤에도 초과면 그때 올린다."""
    slept = []
    monkeypatch.setattr(real_client, "_sleep", lambda s: slept.append(s))
    limited = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초과"})
    route = respx_mock.get(REAL + PRICE).mock(
        side_effect=[limited, limited, limited, ok({"stck_prpr": "1"})]
    )
    assert real_client.get(PRICE, "DOM_PRICE", {})["output"]["stck_prpr"] == "1"
    assert route.call_count == 4 and slept == [0.5, 1.0, 2.0]
    respx_mock.get(REAL + PRICE).mock(side_effect=[limited, limited, limited, limited])
    with pytest.raises(KisApiError) as e:
        real_client.get(PRICE, "DOM_PRICE", {})
    assert e.value.msg_cd == "EGW00201"


def test_rate_limiter_max_wait_raises_busy_instead_of_sleeping():
    """웹 요청은 리미터에서 오래 기다리지 않고 RateLimitBusy(→503) 로 바로 실패한다."""
    from trader.kernel.broker.client import RateLimitBusy, RateLimiter

    clock = {"t": 0.0}
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        clock["t"] += s

    lim = RateLimiter(1, clock=lambda: clock["t"], sleep=sleep)
    lim.acquire()  # 1/s 를 다 썼다
    with lim.max_wait(0.5), pytest.raises(RateLimitBusy):
        lim.acquire()
    assert slept == []  # 상한을 넘기는 대기는 시작도 하지 않는다
    with lim.max_wait(2.0):
        lim.acquire()  # 창 하나만큼의 대기는 상한 안
    assert len(slept) == 1 and slept[0] <= RATE_WINDOW_S
    lim.acquire()  # 상한 밖(기본)에서는 평소처럼 기다린다
    assert len(slept) == 2


def test_get_pages_follows_tr_cont(real_client, respx_mock):
    """응답 헤더 tr_cont 가 F/M 이면 tr_cont:N + ctx_area_* 로 다음 페이지를 받아 output1 을
    잇는다."""
    bal = "/uapi/domestic-stock/v1/trading/inquire-balance"

    def page(rows, more, fk="", nk=""):
        return httpx.Response(
            200,
            headers={"tr_cont": "M" if more else "D"},
            json={
                "rt_cd": "0",
                "msg_cd": "x",
                "msg1": "",
                "output1": rows,
                "output2": [{"tot": "1"}],
                "ctx_area_fk100": fk,
                "ctx_area_nk100": nk,
            },
        )

    route = respx_mock.get(REAL + bal).mock(
        side_effect=[page([{"a": 1}], True, "FK1", "NK1"), page([{"a": 2}], False)]
    )
    data = real_client.get_pages(bal, "DOM_BALANCE", {"CANO": "1", "CTX_AREA_FK100": ""})
    assert [r["a"] for r in data["output1"]] == [1, 2] and data["output2"] == [{"tot": "1"}]
    second = route.calls[1].request
    assert second.headers["tr_cont"] == "N"
    assert second.url.params["CTX_AREA_FK100"] == "FK1"
    assert second.url.params["CTX_AREA_NK100"] == "NK1"
    assert "tr_cont" not in route.calls[0].request.headers


def test_post_gateway_5xx_or_non_json_is_unknown_not_failure(paper_client, respx_mock):
    """전체 검토 O4: 주문 POST 의 게이트웨이 5xx(비JSON)·rt_cd 없는 본문은 '응답 없음'(unknown)."""
    from trader.kernel.broker.errors import UNKNOWN_RESPONSE_CODE

    route = respx_mock.post(PAPER + "/uapi/domestic-stock/v1/trading/order-cash")
    route.mock(return_value=httpx.Response(502, text="<html>Bad Gateway</html>"))
    with pytest.raises(KisApiError) as e:
        paper_client.post("/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {})
    assert e.value.msg_cd == UNKNOWN_RESPONSE_CODE
    route.mock(return_value=httpx.Response(200, json={"output": {}}))
    with pytest.raises(KisApiError) as e:
        paper_client.post("/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {})
    assert e.value.msg_cd == UNKNOWN_RESPONSE_CODE
    # KIS 가 본문으로 준 거부는 그대로(진짜 실패)
    route.mock(
        return_value=httpx.Response(200, json={"rt_cd": "1", "msg_cd": "APBK0013", "msg1": "거부"})
    )
    with pytest.raises(KisApiError) as e:
        paper_client.post("/uapi/domestic-stock/v1/trading/order-cash", "DOM_ORDER_BUY", {})
    assert e.value.msg_cd == "APBK0013"


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError]
)
@pytest.mark.parametrize("failures", [1, 2])
def test_balance_read_recovers_after_transient_transport_error(
    paper_client, respx_mock, monkeypatch, error, failures
):
    """잔고 조회의 일시 통신 오류는 물러나 다시 읽고, 최종 응답을 반환한다."""
    slept = []
    monkeypatch.setattr(paper_client, "_sleep", slept.append)
    bal = "/uapi/domestic-stock/v1/trading/inquire-balance"
    route = respx_mock.get(PAPER + bal).mock(
        side_effect=[error("합성 지연") for _ in range(failures)] + [ok({"x": "1"})]
    )
    assert paper_client.get(bal, "DOM_BALANCE", {})["output"] == {"x": "1"}
    assert route.call_count == failures + 1 and slept == [0.5, 1.0][:failures]


def test_balance_read_gives_up_after_two_transport_retries(paper_client, respx_mock, monkeypatch):
    """최초 조회와 추가 두 번까지 실패하면 잔고를 추측하지 않고 원래 오류를 올린다."""
    slept = []
    monkeypatch.setattr(paper_client, "_sleep", slept.append)
    bal = "/uapi/domestic-stock/v1/trading/inquire-balance"
    route = respx_mock.get(PAPER + bal).mock(side_effect=httpx.ReadTimeout("합성 지연"))
    with pytest.raises(KisApiError) as exc:
        paper_client.get(bal, "DOM_BALANCE", {})
    assert (exc.value.msg_cd, exc.value.tr_id) == ("NETWORK_UNKNOWN", "VTTC8434R")
    assert route.call_count == 3 and slept == [0.5, 1.0]


def test_transport_retry_does_not_reset_total_attempt_budget(paper_client, respx_mock, monkeypatch):
    """한도 오류와 타임아웃이 섞여도 전체 HTTP 시도 네 번을 넘기지 않는다."""
    slept = []
    monkeypatch.setattr(paper_client, "_sleep", slept.append)
    bal = "/uapi/domestic-stock/v1/trading/inquire-balance"
    limited = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "합성 한도"})
    route = respx_mock.get(PAPER + bal).mock(
        side_effect=[
            limited, limited, httpx.ReadTimeout("합성 지연"), httpx.ReadTimeout("합성 지연")
        ]
    )
    with pytest.raises(KisApiError) as exc:
        paper_client.get(bal, "DOM_BALANCE", {})
    assert exc.value.msg_cd == "NETWORK_UNKNOWN"
    assert route.call_count == 4 and slept == [0.5, 1.0, 0.5]


def test_token_error_on_last_attempt_stays_a_broker_error(paper_client, respx_mock, monkeypatch):
    """마지막 시도의 인증 오류도 AssertionError 대신 실제 KIS 코드로 남긴다."""
    monkeypatch.setattr(paper_client, "_sleep", lambda _: None)
    bal = "/uapi/domestic-stock/v1/trading/inquire-balance"
    limited = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "합성 한도"})
    expired = httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "합성 만료"})
    route = respx_mock.get(PAPER + bal).mock(side_effect=[limited, limited, limited, expired])
    with pytest.raises(KisApiError) as exc:
        paper_client.get(bal, "DOM_BALANCE", {})
    assert exc.value.msg_cd == "EGW00123" and route.call_count == 4


@pytest.mark.parametrize("tr_name", ["DOM_ORDER_BUY", "DOM_ORDER_CANCEL"])
def test_order_or_cancel_transport_timeout_is_never_retried(
    paper_client, respx_mock, monkeypatch, tr_name
):
    """주문·취소 무응답은 전송 여부가 불명확하므로 한 번만 보내고 UNKNOWN을 보존한다."""
    slept = []
    monkeypatch.setattr(paper_client, "_sleep", slept.append)
    route = respx_mock.post(PAPER + "/synthetic-order").mock(
        side_effect=httpx.ReadTimeout("합성 지연")
    )
    with pytest.raises(KisApiError) as exc:
        paper_client.post("/synthetic-order", tr_name, {})
    assert exc.value.msg_cd == "NETWORK_UNKNOWN"
    assert route.call_count == 1 and slept == []


def test_rate_limiter_keeps_headroom_under_the_kis_limit():
    """KIS 한도를 꽉 채워 쓰면 1초 창 경계가 서버 집계와 어긋나 초당 한도 오류가 상시 났다(일주일
    약 5,000건) — 창을 1초보다 조금 길게 잡아 여유를 둔다(모의 2건/초처럼 건수를 줄일 수 없는
    한도에도 통한다)."""
    assert 1.1 <= RATE_WINDOW_S <= 1.25
    now = [0.0]
    slept: list[float] = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    rl = RateLimiter(2, clock=lambda: now[0], sleep=sleep)
    rl.acquire()
    rl.acquire()
    now[0] = 1.02  # 1초는 지났지만 창(RATE_WINDOW_S)은 아직
    rl.acquire()
    assert slept and abs(now[0] - RATE_WINDOW_S) < 1e-6


@pytest.mark.parametrize("name", ["OVS_BALANCE", "OVS_CCLD_US"])
def test_paper_service_delay_retries_read_once(paper_client, respx_mock, monkeypatch, name):
    from trader.kernel.broker.tr_ids import path

    waits = []
    monkeypatch.setattr(paper_client, "_sleep", waits.append)
    delay = httpx.Response(200, json={"rt_cd": "1", "msg_cd": "90020000", "msg1": "합성 지연"})
    route = respx_mock.get(PAPER + path(name)).mock(
        side_effect=[delay, ok({"x": "1"}), delay, delay]
    )
    assert paper_client.get(path(name), name, {})["output"] == {"x": "1"}
    with pytest.raises(KisApiError) as err:
        paper_client.get(path(name), name, {})
    assert err.value.msg_cd == "90020000" and route.call_count == 4
    assert waits == [0.5, 0.5]


def test_paper_service_delay_never_resubmits_order(paper_client, respx_mock):
    from trader.kernel.broker.tr_ids import path

    name = "OVS_ORDER_SELL_US"
    route = respx_mock.post(PAPER + path(name)).mock(
        return_value=httpx.Response(
            200, json={"rt_cd": "1", "msg_cd": "90020000", "msg1": "합성 지연"}
        )
    )
    with pytest.raises(KisApiError):
        paper_client.post(path(name), name, {})
    assert route.call_count == 1


def test_paper_service_delay_after_rate_limit_uses_remaining_budget(
    paper_client, respx_mock, monkeypatch
):
    from trader.kernel.broker.tr_ids import path

    monkeypatch.setattr(paper_client, "_sleep", lambda _: None)
    name = "OVS_CCLD_US"
    route = respx_mock.get(PAPER + path(name)).mock(
        side_effect=[
            httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00215"}),
            httpx.Response(200, json={"rt_cd": "1", "msg_cd": "90020000"}),
            ok({"x": "1"}),
        ]
    )
    assert paper_client.get(path(name), name, {})["output"] == {"x": "1"}
    assert route.call_count == 3


@pytest.mark.parametrize("name, rows", [("OVS_BALANCE", "output1"), ("OVS_CCLD_US", "output")])
def test_strict_read_rejects_missing_rows_on_later_page(paper_client, respx_mock, name, rows):
    from trader.kernel.broker.tr_ids import path

    respx_mock.get(PAPER + path(name)).mock(
        side_effect=[
            httpx.Response(
                200, headers={"tr_cont": "M"}, json={"rt_cd": "0", rows: [{"pdno": "SYN"}]}
            ),
            httpx.Response(200, json={"rt_cd": "0"}),
        ]
    )
    with pytest.raises(KisApiError, match="INCOMPLETE"):
        paper_client.get_pages(path(name), name, {}, output_key=rows, strict=True)
