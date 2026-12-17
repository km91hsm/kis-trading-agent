"""잔고 시점의 현물 보유손익과 누적 체결손익."""

from datetime import date, datetime
from decimal import Decimal

import pytest

from tests.features.accounts.conftest import make_account
from trader.features.accounts.pnl import account_pnl
from trader.features.accounts.settings import to_broker_account
from trader.features.spot.fills import sync_fills
from trader.kernel.broker.fake import FakeBroker
from trader.kernel.broker.models import Fill
from trader.kernel.execution import ledger

AS_OF = "2026-11-03T02:00:00+00:00"
BEFORE = "2026-10-01T00:00:00+00:00"


def snapshot(*positions):
    return {"date": "2026-11-03", "nav": "1000", "cash": "100", "positions": list(positions)}


def position(qty, avg, current, value=None):
    return {
        "ticker": "ONE", "market": "KR", "qty": qty, "avg_price": avg,
        "current_price": current, "eval_amount": value,
    }


def fill(
    conn, side, qty, price, *, at=BEFORE, account="test", market="KR", asset="stock",
    ticker="ONE", origin="llm", legacy=False,
):
    oid = ledger.insert_order(
        conn, decision_id=None, account_id=account, ticker=ticker, market=market, side=side,
        qty=1, price=None, order_type="MARKET", status="filled", order_no=None, message="",
        mode="auto", created_at=at, asset=asset, origin=origin,
    )
    if legacy:
        conn.execute(
            "INSERT INTO fills(order_id, account_id, qty, price, filled_at, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (oid, account, qty, price, at, at),
        )
    else:
        conn.execute(
            "INSERT INTO fills(order_id, account_id, qty, price, filled_at, ticker, market, side, "
            "observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (oid, account, qty, price, at, ticker, market, side, at),
        )


def pnl(conn, snap, at=AS_OF):
    return account_pnl(conn, "test", "KR", snap, at)


def test_realized_average_cost_multiple_sells_flat_and_reentry(conn):
    # 매도마다 당시 이동평균 원가를 적용한다. +60, +60, -20. 마지막 보유분은 -15.
    for side, qty, price, origin in [
        ("BUY", 2, "80", "llm"), ("BUY", 2, "120", "external"), ("SELL", 2, "130", "scalp"),
        ("BUY", 2, "200", "rebalance"), ("SELL", 4, "165", "stop"),
        ("BUY", 4, "50", "hedge"), ("SELL", 1, "30", "external"),
    ]:
        fill(conn, side, qty, price, origin=origin, legacy=origin == "llm")
    assert pnl(conn, snapshot(position(3, "50", "45"))) == (Decimal("-15"), Decimal("85"))


def test_account_market_asset_and_cutoff_isolation(conn):
    fill(conn, "BUY", 1, "18.25")
    fill(conn, "SELL", 1, "17.15", at=AS_OF, legacy=True)
    for other in [
        {"market": "US"}, {"account": "other"}, {"asset": "fo"},
        {"at": "2026-11-03T02:00:01+00:00"},
    ]:
        fill(conn, "SELL", 1, "70", **other)
    assert pnl(conn, snapshot()) == (Decimal("0"), Decimal("-1.10"))


def test_cost_kept_by_ticker_in_chronological_order(conn):
    fill(conn, "SELL", 1, "12", at=AS_OF)
    fill(conn, "BUY", 1, "100", ticker="TWO")
    fill(conn, "BUY", 1, "10", legacy=True)
    assert pnl(conn, snapshot(position(1, "100", "110") | {"ticker": "TWO"})) == (10, 12)


def test_snapshot_only_holdings_and_observed_cash_only_account(conn):
    assert pnl(conn, snapshot(position(3, "8", "0", "28"))) == (4, 4)
    assert pnl(conn, snapshot(position(3, "8", "7.50", "0"))) == (Decimal("-1.50"),) * 2
    assert pnl(conn, snapshot()) == (0, 0)
    assert pnl(conn, None) == (None, None)
    assert pnl(conn, snapshot() | {"nav": None}, None) == (None, None)


@pytest.mark.parametrize("bad_position", [
    position(2, "0", "11", "22"), position(2, None, "11", "22"),
    position(2, "10", None), position(2, "10", "0", "0"),
    position(2, "10", "NaN", "Infinity"), position(0, "10", "11"),
])
def test_incomplete_holding_makes_both_values_unavailable(conn, bad_position):
    assert pnl(conn, snapshot(position(2, "5", "6"), bad_position)) == (None, None)


@pytest.mark.parametrize(("side", "qty", "price"), [
    ("SELL", 3, "100"), ("SELL", 0, "100"), ("BUY", 1.5, "2"),
    ("BUY", 1, "0"), ("SELL", 1, "NaN"), ("BUY", -1, "8"), ("BUY", 1, "bad"),
])
def test_invalid_fill_or_unmatched_sale_keeps_only_observed_holdings(conn, side, qty, price):
    fill(conn, "BUY", 2, "5")
    fill(conn, side, qty, price)
    assert pnl(conn, snapshot(position(2, "5", "6"))) == (2, None)


def test_cutoff_compares_instants_with_offsets_and_microseconds(conn):
    fill(conn, "BUY", 2, "10")
    fill(conn, "SELL", 1, "30", at="2026-11-03T11:00:00.123456+09:00")
    fill(conn, "SELL", 1, "50", at="2026-11-02T21:00:00.123457-05:00")
    assert pnl(conn, snapshot(position(1, "10", "10")), "2026-11-03T02:00:00.123456Z") == (0, 20)


def test_zero_fraction_boundary_excludes_next_microsecond(conn):
    fill(conn, "BUY", 1, "10", at=AS_OF)
    fill(conn, "SELL", 1, "30", at="2026-11-03T02:00:00.000001+00:00")
    assert pnl(conn, snapshot(position(1, "10", "10")), "2026-11-03T02:00:00Z") == (0, 0)


def test_sort_uses_instant_then_fill_id_for_same_instant(conn):
    fill(conn, "SELL", 1, "30", at="2026-11-01T01:00:00.000001Z")
    fill(conn, "BUY", 1, "10", at="2026-11-01T10:00:00+09:00")
    fill(conn, "BUY", 1, "14", at="2026-11-01T10:00:01+09:00")
    fill(conn, "SELL", 1, "15", at="2026-11-01T01:00:01Z")
    assert pnl(conn, snapshot()) == (0, 21)


def test_unreadable_fill_time_leaves_only_observed_holdings(conn):
    fill(conn, "BUY", 2, "10", at="unknown")
    assert pnl(conn, snapshot(position(2, "10", "12"))) == (4, None)


@pytest.fixture
def observe_at(monkeypatch):
    def set_clock(at):
        monkeypatch.setattr(ledger, "now_iso", lambda **_: at)

    return set_clock


def test_late_cumulative_fill_requires_fresh_balance_even_with_same_row_id(conn, observe_at):
    acct = make_account("test", "paper", "auto")
    day = date(2026, 11, 3)
    buy = Fill(order_no="B", ticker="ONE", market="KR", side="BUY", qty=3, price=Decimal("10"),
               filled_at=datetime.fromisoformat(BEFORE))
    sell = Fill(order_no="S", ticker="ONE", market="KR", side="SELL", qty=1, price=Decimal("20"),
                filled_at=datetime.fromisoformat(AS_OF))
    broker = FakeBroker(to_broker_account(acct), fills={("KR", day): [buy, sell]})
    observe_at("2026-11-03T02:15:00+00:00")
    sync_fills(conn, broker, acct, day)
    partial_balance_at = "2026-11-03T02:30:00+00:00"
    partial_balance = snapshot(position(2, "10", "12"))
    assert pnl(conn, partial_balance, partial_balance_at) == (4, 14)
    old_id = conn.execute("SELECT id FROM fills WHERE side='SELL'").fetchone()[0]

    observe_at("2026-11-03T03:00:00+00:00")
    broker.fills[("KR", day)] = [buy, sell.model_copy(update={"qty": 3})]
    sync_fills(conn, broker, acct, day)
    assert conn.execute("SELECT id FROM fills WHERE side='SELL'").fetchone()[0] == old_id
    assert pnl(conn, partial_balance, partial_balance_at) == (4, None)
    assert pnl(conn, snapshot(), "2026-11-03T03:00:00.000001Z") == (0, 30)


def test_late_round_trip_cannot_be_added_to_old_cash_only_balance(conn, observe_at):
    # 잔고의 기말 수량이 같더라도 해당 시각에 실제 체결됐는지 알 수 없다.
    acct = make_account("test", "paper", "auto")
    day = date(2026, 11, 3)
    buy = Fill(order_no="B", ticker="ONE", market="KR", side="BUY", qty=1, price=Decimal("10"),
               filled_at=datetime.fromisoformat(BEFORE))
    sell = buy.model_copy(update={"order_no": "S", "side": "SELL", "price": Decimal("30")})
    stale = "2026-11-03T02:30:00+00:00"
    observe_at("2026-11-03T02:30:00.000001+00:00")
    broker = FakeBroker(to_broker_account(acct), fills={("KR", day): [buy, sell]})
    sync_fills(conn, broker, acct, day)
    assert pnl(conn, snapshot(), stale) == (0, None)
    assert pnl(conn, snapshot(), "2026-11-03T02:30:00.000002Z") == (0, 20)


def test_initial_holding_missing_from_trades_cannot_price_partial_sale(conn):
    fill(conn, "BUY", 1, "150")
    fill(conn, "SELL", 1, "130")
    assert pnl(conn, snapshot(position(1, "100", "130"))) == (30, None)


def test_residual_cost_must_agree_with_broker_to_report_realized(conn):
    fill(conn, "BUY", 2, "10")
    fill(conn, "BUY", 1, "11")
    fill(conn, "SELL", 1, "12")
    assert pnl(conn, snapshot(position(2, "10.50", "11"))) == (1, None)
    held, total = pnl(conn, snapshot(position(2, "10.33", "11")))
    assert held == Decimal("1.34") and total.quantize(Decimal(".01")) == Decimal("3.01")


def test_registration_boundary_excludes_earlier_trades_including_late_observations(conn):
    fill(conn, "SELL", 1, "10", at=BEFORE)
    fill(conn, "BUY", 1, "20", at=AS_OF)
    fill(conn, "SELL", 1, "32", at=AS_OF)
    assert account_pnl(conn, "test", "KR", snapshot(), AS_OF, since=AS_OF) == (0, 12)


def test_registration_generation_tags_external_fill_from_current_broker(conn, observe_at):
    observe_at(AS_OF)
    old_registration = "2026-09-01T00:00:00+00:00"
    registration = "2026-09-20T00:00:00+00:00"
    day = date(2026, 11, 3)
    current_acct = make_account("test", "paper", "auto").model_copy(
        update={"registered_at": registration}
    )
    broker = FakeBroker(to_broker_account(current_acct))
    for gen, buy_price, sell_price in [(old_registration, "50", "80"), (registration, "10", "16")]:
        acct = current_acct.model_copy(update={"registered_at": gen})
        buy = Fill(order_no=gen + "B", ticker="ONE", market="KR", side="BUY", qty=1,
                   price=Decimal(buy_price), filled_at=datetime.fromisoformat(BEFORE))
        sell = buy.model_copy(update={"order_no": gen + "S", "side": "SELL",
                                      "price": Decimal(sell_price)})
        broker.fills[("KR", day)] = [buy, sell]
        sync_fills(conn, broker, acct, day)
    assert account_pnl(conn, "test", "KR", snapshot(), AS_OF,
                       since=registration, registered_at=registration) == (0, 6)


def test_newly_tagged_fill_matched_to_order_from_before_registration_is_uncertain(conn):
    fill(conn, "BUY", 1, "10", at=AS_OF)
    fill(conn, "SELL", 1, "30", at=AS_OF)
    conn.execute("UPDATE fills SET account_registered_at=?", (AS_OF,))
    conn.execute("UPDATE orders SET created_at=? WHERE side='SELL'", (BEFORE,))
    assert account_pnl(conn, "test", "KR", snapshot(), AS_OF,
                       since=AS_OF, registered_at=AS_OF) == (0, None)
