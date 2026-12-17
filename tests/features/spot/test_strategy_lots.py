"""신규 전략 주문·체결 연결과 계좌별 손절·만기 청산."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.features.spot.conftest import make_account
from tests.features.spot.helpers import ok_decision
from trader.features.accounts.settings import to_broker_account
from trader.features.spot import executor, monitor, positions_view, strategy_lots
from trader.features.spot import ledger as spot_ledger
from trader.kernel.broker.fake import FakeBroker, FakeMarket
from trader.kernel.broker.models import Cash, Position
from trader.kernel.execution import ledger
from trader.kernel.execution.idem import ExecKeyStore

ENTRY = datetime(2026, 11, 2, 6, 19, tzinfo=UTC)  # 월, 15:19 KST
DAY = date(2026, 10, 30)
ACCT = "paper-main"
TICKER = "005930"


def _reserve(conn, *, key="key", hold=5, atr="2", stop_pct=-0.15, at=ENTRY):
    assert ExecKeyStore(conn).claim(key, now=at.isoformat())
    strategy_lots.remember(conn, key, ACCT, "KR", TICKER, DAY, "test", Decimal(atr), hold, stop_pct)


def _order(
    conn, *, side="BUY", at=ENTRY, qty=10, account=ACCT, market="KR", key=None, ticker=TICKER
):
    oid = ledger.insert_order(
        conn,
        decision_id=None,
        account_id=account,
        ticker=ticker,
        market=market,
        side=side,
        qty=qty,
        order_type="LIMIT",
        price=Decimal(101),
        status="accepted",
        order_no="0001",
        message="",
        mode="auto",
        created_at=at.isoformat(),
    )
    if key:
        ExecKeyStore(conn).bind(key, order_id=oid)
    return oid


def _fill(conn, oid, qty=10, at=ENTRY, price=100):
    order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    ledger.insert_fill(
        conn,
        order_id=oid,
        account_id=order["account_id"],
        market=order["market"],
        ticker=order["ticker"],
        side=order["side"],
        qty=qty,
        price=Decimal(price),
        filled_at=at.isoformat(),
        order_no=order["order_no"],
    )
    ledger.update_order_fill(
        conn, oid, filled_qty=qty, status="filled" if qty == order["qty"] else "partial"
    )


def _open(conn, qty=10, **kw):
    _reserve(conn, **kw)
    oid = _order(conn, key="key")
    _fill(conn, oid, qty)
    return oid


def test_stale_or_released_claim_cannot_capture_unrelated_order(conn):
    _reserve(conn)
    keys = ExecKeyStore(conn)
    keys.release("key")
    assert not conn.execute("SELECT * FROM spot_strategy_lots").fetchall()
    _reserve(conn)
    assert keys.claim("key", now=(ENTRY + timedelta(minutes=15)).isoformat())
    _fill(conn, _order(conn, key="key"))
    assert not strategy_lots.managed(conn, ACCT, "KR", TICKER)


def test_partial_fills_survive_key_reuse_and_close_only_once(conn):
    _reserve(conn)
    keys = ExecKeyStore(conn)
    keys.bind("key", approval_id=31)
    assert not strategy_lots.managed(conn, ACCT, "KR", TICKER)
    oid = _order(conn, key="key")
    _fill(conn, oid, 4)
    ledger.set_order_status(conn, oid, "expired")
    assert keys.claim("key", now=(ENTRY + timedelta(days=1)).isoformat())
    keys.release("key")
    assert strategy_lots.managed(conn, ACCT, "KR", TICKER)
    assert not strategy_lots.managed(conn, "other", "KR", TICKER)
    assert not strategy_lots.managed(conn, ACCT, "US", TICKER)
    assert not strategy_lots.managed(
        conn, ACCT, "KR", TICKER, registered_at=(ENTRY + timedelta(hours=1)).isoformat()
    )
    _fill(conn, _order(conn, side="SELL", account="other"), 4)
    _fill(conn, _order(conn, side="SELL", market="US"), 4)
    _fill(conn, _order(conn, side="SELL"), 3, at=ENTRY + timedelta(minutes=1))
    assert strategy_lots.managed(conn, ACCT, "KR", TICKER)
    _fill(conn, _order(conn, side="SELL"), 1, at=ENTRY + timedelta(minutes=2))
    _fill(conn, _order(conn), at=ENTRY + timedelta(minutes=3))
    assert not strategy_lots.managed(conn, ACCT, "KR", TICKER)


def _ctx(conn, settings, *, price=101, qty=10, bar=None, mode="auto", paused=False, market="KR"):
    acct = make_account(ACCT, "paper", mode, markets=[market])
    ticker = TICKER if market == "KR" else "SYN"
    currency = "KRW" if market == "KR" else "USD"
    pos = Position(
        ticker=ticker,
        market=market,
        exchange=None if market == "KR" else "NAS",
        qty=qty,
        avg_price=Decimal(100),
        current_price=Decimal(price),
        eval_amount=Decimal(price) * qty,
        pnl_pct=0,
    )
    broker = FakeBroker(
        to_broker_account(acct),
        positions=[pos],
        cash={market: Cash(currency=currency, total=Decimal(10000), available=Decimal(10000))},
    )
    ev = SimpleNamespace(
        strategy_bar=lambda conn, market, now, ticker, holiday_fn, settings: bar,
        update_breaker=lambda *args, **kw: None,
    )
    ex = executor.ExecContext(
        settings=settings,
        accounts=[acct],
        conn=conn,
        brokers={ACCT: broker},
        policy=lambda c, a: (mode, None),
        paused=lambda c: paused,
        ports={"evaluation": ev},
        holiday_fn=lambda market, d: False,
    )
    return monitor.MonitorContext(
        exec=ex, market_client=FakeMarket(prices={ticker: Decimal(price)})
    )


def _tick(ctx, days, *, minute=19):
    now = (ENTRY + timedelta(days=days)).replace(minute=minute)
    ctx.exec.now = lambda: now
    result = monitor.monitor_once(ctx, market="KR", today=now.date())
    assert not result.get("errors")
    return result["stop_loss_orders"]


def _decision(conn, day):
    spot_ledger.ingest_checkpoint(
        conn,
        day,
        "KR",
        TICKER,
        "30_decision",
        {"data": ok_decision(ticker=TICKER, stop_loss=99, take_profit=120)},
    )


def test_strategy_ignores_llm_stop_but_keeps_paused_immediate_protection(conn, settings):
    _open(conn)
    _decision(conn, date(2026, 11, 4))
    ctx = _ctx(conn, settings, price=95, paused=True)
    assert _tick(ctx, 2, minute=14) == 0  # 장중 ATR 선 이탈은 다음 종가 청산 근거가 아니다.
    ctx.market_client.prices[TICKER] = Decimal(85)
    assert _tick(ctx, 2, minute=14) == 1
    row = conn.execute("SELECT * FROM orders WHERE side='SELL'").fetchone()
    assert row["origin"] == "stop" and row["decision_id"] is None


def test_close_breach_sells_only_at_next_close_and_retries_residual(conn, settings):
    _open(conn, qty=4, hold=20)
    ctx = _ctx(conn, settings, bar={"day": "2026-11-03", "close": 96.0}, paused=True)
    assert _tick(ctx, 2, minute=14) == 0
    assert _tick(ctx, 2, minute=15) == 1
    assert _tick(ctx, 2, minute=16) == 0
    broker = ctx.exec.brokers[ACCT]
    assert [o.qty for o in broker.orders] == [4]
    oid = conn.execute("SELECT id FROM orders WHERE side='SELL'").fetchone()[0]
    _fill(conn, oid, 3, at=ENTRY + timedelta(days=2))
    ledger.set_order_status(conn, oid, "expired")
    ctx = _ctx(conn, settings, bar={"day": "2026-11-04", "close": 105.0}, qty=7)
    assert _tick(ctx, 3) == 1
    assert [o.qty for o in ctx.exec.brokers[ACCT].orders] == [1]


@pytest.mark.parametrize(
    "day,close",
    [
        ("2026-10-30", 80),
        ("2026-11-02", 90),
        ("2026-11-04", 94),
        ("2026-11-05", 93),
        ("2026-11-03", 0),
        ("2026-11-03", 96.01),
    ],
)
def test_no_entry_day_incomplete_or_invalid_bar_exit(conn, settings, day, close):
    _open(conn)
    ctx = _ctx(conn, settings, bar={"day": day, "close": close})
    assert _tick(ctx, 2) == 0


def test_stop_distance_is_capped_at_entry_risk_limit(conn, settings):
    _open(conn, atr="12", stop_pct=-0.1)
    ctx = _ctx(conn, settings, bar={"day": "2026-11-03", "close": 90})
    assert _tick(ctx, 2) == 1


@pytest.mark.parametrize("hold,before,due", [(5, 7, 8), (20, 28, 29)])
def test_expiry_counts_sessions_after_fill_without_daily_data(conn, settings, hold, before, due):
    _open(conn, hold=hold)
    ctx = _ctx(conn, settings)
    ctx.exec.holiday_fn = lambda market, d: d == date(2026, 11, 4)
    assert _tick(ctx, before) == 0
    assert _tick(ctx, due, minute=14) == 0
    assert _tick(ctx, due, minute=29) == 1


@pytest.mark.parametrize("mode,dry_run", [("off", False), ("auto", True)])
def test_expiry_cannot_bypass_account_or_dry_run(conn, settings, mode, dry_run):
    _open(conn)
    ctx = _ctx(conn, settings, mode=mode)
    ctx.dry_run = dry_run
    assert _tick(ctx, 7) == 0
    broker = ctx.exec.brokers[ACCT]
    assert not broker.orders and not broker.cancelled


def test_holdings_view_uses_entry_policy_only_for_its_account(conn, settings):
    _open(conn)
    _decision(conn, date(2026, 11, 4))
    accounts = [make_account(a, "paper", "auto") for a in (ACCT, "other")]
    for account in accounts:
        ledger.snapshot_positions(
            conn,
            account_id=account.id,
            market="KR",
            d=date(2026, 11, 4),
            nav=10000,
            cash=9000,
            positions=[
                dict(ticker=TICKER, qty=10, avg_price=100, current_price=100, eval_amount=1000)
            ],
        )
    deps = SimpleNamespace(
        settings=settings, ports={"accounts": SimpleNamespace(accounts=lambda: accounts)}
    )
    new, old = [positions_view.account_rows(conn, deps, a, "KR")[0] for a in accounts]
    assert new["horizon_days"] == 5 and new["plan"] is None and new["target"] is None
    assert Decimal(new["stop"]["level"]) == 96 and "종가" in new["stop"]["source"]
    assert old["target"] and Decimal(old["stop"]["level"]) == 99
    merged = positions_view.overview(conn, deps)["markets"]["KR"]["envs"]["paper"]["positions"][0]
    assert Decimal(merged["stop"]["level"]) == 96 and merged["target"] is None


def test_preclose_breach_survives_missed_window_or_session_restart(conn, settings):
    _open(conn, hold=20)
    ctx = _ctx(conn, settings, bar={"day": "2026-11-03", "close": 95})
    assert _tick(ctx, 2, minute=14) == 0
    # 당일 마감 전에 프로그램이 종료됐다. 다음 거래일에 어제의 이탈 신호를 잃지 않는다.
    restarted = _ctx(conn, settings, bar={"day": "2026-11-04", "close": 103})
    assert _tick(restarted, 3, minute=15) == 1


def test_trigger_persists_even_if_price_is_missing_then_recovers(conn, settings):
    _open(conn, hold=20)
    ctx = _ctx(conn, settings, bar={"day": "2026-11-03", "close": 95})
    ctx.market_client.fail.add("get_price_kr")
    assert _tick(ctx, 2, minute=15) == 0
    assert _tick(_ctx(conn, settings), 3, minute=15) == 1


def test_unfilled_or_expired_buy_never_causes_time_based_sell(conn, settings):
    _reserve(conn)
    oid = _order(conn, key="key")
    ctx = _ctx(conn, settings)
    assert _tick(ctx, 7) == 0
    ledger.set_order_status(conn, oid, "expired")
    _fill(conn, _order(conn), at=ENTRY + timedelta(days=8))
    assert _tick(ctx, 14) == 0


def test_expiry_respects_scalp_quantity_and_exec_dry_run(conn, settings):
    _open(conn)
    ctx = _ctx(conn, settings)
    ctx.ports = {"scalp": SimpleNamespace(open_legs=lambda *args: {(ACCT, TICKER): 8})}
    ctx.exec.dry_run = True
    assert _tick(ctx, 7) == 0
    ctx.exec.dry_run = False
    assert _tick(ctx, 7) == 1
    assert ctx.exec.brokers[ACCT].orders[0].qty == 2


def test_us_expiry_counts_local_holidays_and_honors_early_close(conn, settings):
    at = datetime(2026, 11, 19, 20, 51, tzinfo=UTC)
    assert ExecKeyStore(conn).claim("us", now=at.isoformat())
    strategy_lots.remember(
        conn, "us", ACCT, "US", "SYN", date(2026, 11, 18), "test", Decimal("2"), 5, -0.15
    )
    oid = _order(conn, key="us", market="US", ticker="SYN", at=at)
    _fill(conn, oid, at=at)
    ctx = _ctx(conn, settings, market="US")
    ctx.exec.holiday_fn = None
    # 20·23·24·25일과 추수감사절 다음 날인 27일(13:00 ET 조기 종료).
    ctx.exec.now = lambda: datetime(2026, 11, 27, 17, 44, tzinfo=UTC)
    assert monitor.monitor_once(ctx, market="US", today=date(2026, 11, 27))["stop_loss_orders"] == 0
    ctx.exec.now = lambda: datetime(2026, 11, 27, 17, 45, tzinfo=UTC)
    assert monitor.monitor_once(ctx, market="US", today=date(2026, 11, 27))["stop_loss_orders"] == 1
    order = ctx.exec.brokers[ACCT].orders[0]
    assert order.side == "SELL" and order.order_type == "LIMIT" and order.exchange == "NAS"


@pytest.mark.parametrize("mode,paused", [("auto", True), ("approve", False)])
def test_pure_expiry_honors_pause_and_approval(conn, settings, mode, paused):
    _open(conn)
    ctx = _ctx(conn, settings, mode=mode, paused=paused)
    ctx.exec.market_client = ctx.market_client
    assert not _tick(ctx, 7)
    assert not ctx.exec.brokers[ACCT].orders
    pending = ledger.pending_approvals(conn)
    if paused:
        assert not pending
    else:
        assert len(pending) == 1
        assert executor.approve(ctx.exec, pending[0]["id"])["ok"]
        assert len(ctx.exec.brokers[ACCT].orders) == 1
