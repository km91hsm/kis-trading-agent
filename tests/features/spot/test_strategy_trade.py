"""계좌의 현물 선택과 장전 가상 비교를 분리하고 실제 집행 안전 장치를 검사한다."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.features.evaluation.test_policy_signal_view import record as record
from tests.features.spot.conftest import T0, D, make_account
from tests.features.spot.helpers import ok_decision
from tests.features.spot.test_executor_regime import _ctx, _manual, _set_regime
from trader.features.spot import executor
from trader.features.spot.schemas import Decision
from trader.kernel.broker.models import Position, Quote
from trader.kernel.ledger import control

NOW = T0.replace(hour=6, minute=16)
TICKER = "005930"
VARIANT = "short-half-5-pass"


def test_window():
    from trader.features.spot.strategy_trade import closing

    assert closing("KR", NOW)
    assert not closing("KR", NOW.replace(minute=14))
    assert not closing("KR", NOW.replace(minute=30))
    assert not closing("KR", NOW + timedelta(days=1))
    early = datetime(2026, 11, 27, 17, 47, tzinfo=UTC)
    assert closing("US", early)
    assert not closing("US", early + timedelta(minutes=14))


@pytest.fixture
def env(conn, ports, settings, monkeypatch):
    from trader.features.spot import strategy, strategy_trade

    settings.policy_trial.enabled = True
    a = make_account("paper-main", "paper", "auto", markets=["KR", "US"])
    other = make_account("second", "paper", "auto", markets=["KR", "US"])
    ctx = _ctx(ports, settings, conn, accounts=[a, other])
    ctx.now = lambda: NOW
    ctx.holiday_fn = lambda m, d: False
    _set_regime(conn, "bear")
    strategy.save(
        conn,
        a.id,
        "KR",
        VARIANT,
        expected_revision="",
        reason="합성 테스트",
        actor="user",
        now=T0 - timedelta(days=1),
        account=a,
    )
    q = Quote(
        ticker=TICKER, market="KR", price=Decimal("50000"), volume=100, asof=NOW, change_pct=0.02
    )
    ctx.market_client = SimpleNamespace(get_price_kr=lambda t: q)
    signal = dict(
        variant=VARIANT,
        allocation_reason="장전 전략",
        day=(D - timedelta(days=1)).isoformat(),
        created_at=T0.replace(hour=0).isoformat(),
        hold=5,
        weight=0.025,
        cap=0.1,
        picks=[
            dict(
                ticker=TICKER, close=49000, atr=1000, target=60000, forced=False, reason="합성 근거"
            )
        ],
    )
    monkeypatch.setattr(ports["evaluation"], "strategy_signal", lambda *args: signal, raising=False)
    return SimpleNamespace(
        ctx=ctx,
        conn=conn,
        q=q,
        a=a,
        signal=signal,
        broker=ctx.brokers[a.id],
        other=ctx.brokers[other.id],
        run=lambda: strategy_trade.run(ctx, "KR"),
    )


def test_choice_isolated_and_guarded(env):
    e = env
    e.run()
    assert len(e.broker.orders) == 1 and not e.other.orders
    assert e.broker.orders[0].qty == 5
    assert e.broker.orders[0].order_type == "LIMIT"
    assert (
        e.conn.execute(
            "SELECT COUNT(*) FROM spot_strategy_lots WHERE order_id IS NOT NULL"
        ).fetchone()[0]
        == 1
    )
    e.run()
    assert len(e.broker.orders) == 1
    _set_regime(e.conn, "bull", 0)
    d = Decision(**ok_decision(ticker="000660"))
    executor.execute(e.ctx, d, date=D, market="KR", price=Decimal(70000), dry_run=False)
    assert len(e.broker.orders) == 1 and len(e.other.orders) == 1
    assert not e.conn.execute("SELECT * FROM policy_days").fetchall()


@pytest.mark.parametrize(
    "condition",
    [
        "off",
        "paused",
        "dry",
        "manual",
        "kill",
        "missing_regime",
        "halt",
        "volume",
        "chase",
        "stale",
        "no_return",
        "late",
        "absent",
        "disabled",
        "held",
        "total",
        "holiday",
    ],
)
def test_fail_closed(env, condition, monkeypatch):
    e = env
    if condition == "off":
        e.ctx.policy = lambda *_: ("off", None)
    elif condition == "paused":
        control.set_flag(e.conn, "paused", True)
    elif condition == "dry":
        e.ctx.dry_run = True
    elif condition == "manual":
        _manual(e.conn, "RISK_OFF")
    elif condition == "kill":
        monkeypatch.setattr(e.ctx.ports["regime"], "killswitch_reason", lambda *_: "중단")
    elif condition == "missing_regime":
        del e.ctx.ports["regime"]
    elif condition == "halt":
        e.q.halted = True
    elif condition == "volume":
        e.q.volume = 0
    elif condition == "chase":
        e.q.change_pct = 0.25
    elif condition == "stale":
        e.q.asof = T0
    elif condition == "no_return":
        e.signal["picks"][0]["target"] = 50500
    elif condition == "late":
        e.signal["created_at"] = (T0 - timedelta(days=2)).isoformat()
    elif condition == "absent":
        monkeypatch.setattr(e.ctx.ports["evaluation"], "strategy_signal", lambda *_: None)
    elif condition == "disabled":
        e.ctx.settings.policy_trial.enabled = False
    elif condition == "holiday":
        e.ctx.holiday_fn = lambda *_: True
    else:
        e.broker.positions = [
            Position(
                ticker=TICKER if condition == "held" else "000660",
                market="KR",
                qty=30,
                avg_price=Decimal(50000),
                current_price=Decimal(50000),
                eval_amount=Decimal(1500000),
                pnl_pct=0,
            )
        ]
    e.run()
    assert not e.broker.orders and not e.other.orders
    assert not e.conn.execute("SELECT 1 FROM approvals").fetchone()


@pytest.mark.parametrize("condition", ["ok", "modified", "halt", "manual", "expired", "cash"])
def test_approval_rechecks_policy(env, condition):
    e = env
    e.ctx.policy = lambda *_: ("approve", None)
    e.run()
    aid = e.conn.execute("SELECT id FROM approvals").fetchone()[0]
    assert not e.broker.orders
    if condition == "modified":
        e.signal["picks"][0]["atr"] = 2250
    if condition == "halt":
        e.q.halted = True
    if condition == "manual":
        _manual(e.conn, "RISK_OFF")
    if condition == "expired":
        e.ctx.now = lambda: NOW.replace(minute=30)
    if condition == "cash":
        e.broker.cash["KR"].available = Decimal(1000)
    r = executor.approve(e.ctx, aid)
    assert r["ok"] == (condition == "ok"), r
    assert len(e.broker.orders) == int(condition == "ok")


def test_ranked_gate_uses_reward_to_risk_instead_of_regime_and_confidence(settings):
    from trader.features.spot import rules

    dec = Decision(
        **ok_decision(
            ticker=TICKER,
            limit_price=50000,
            stop_loss=48000,
            take_profit=54000,
            confidence=0,
            target_weight=0.05,
        )
    )
    pf = rules.Portfolio("paper-main", "KR", Decimal(10000000), Decimal(10000000))
    kw = dict(
        limits=settings.risk,
        stance="normal",
        market="KR",
        price=Decimal(50000),
        today=D,
        regime="bear",
    )
    assert not rules.evaluate(dec, pf, **kw).approved
    result = rules.evaluate(dec, pf, ranked=True, **kw)
    assert result.approved and result.adjusted_qty == 10
    dec.take_profit = 51000
    assert not rules.evaluate(dec, pf, ranked=True, **kw).approved


@pytest.mark.parametrize("market,dry", [("KR", False), ("US", False), ("KR", True)])
def test_daily_auto_from_saved_debate_to_monitor(
    project, conn, ports, settings, record, monkeypatch, market, dry
):
    from tests.features.evaluation.test_policy_signal_view import KR_PRE, US_PRE
    from tests.features.spot.test_jobs import _monitor_deps, _MonitorPort
    from trader.features.spot import jobs, strategy

    account = make_account("paper-main", "paper", "auto", markets=["KR", "US"])
    ctx = _ctx(ports, settings, conn, accounts=[account])
    pre = KR_PRE if market == "KR" else US_PRE
    now = (
        datetime(2026, 10, 22, 6, 18, tzinfo=UTC)
        if market == "KR"
        else datetime(2026, 10, 22, 19, 48, tzinfo=UTC)
    )
    strategy.save(
        conn,
        account.id,
        market,
        "auto-5-pass",
        expected_revision="",
        reason="장전 합성 검증",
        actor="user",
        now=pre - timedelta(hours=1),
        account=account,
    )
    port = record(market, start=pre)

    def quote(ticker, exchange=None):
        return Quote(
            ticker=ticker,
            market=market,
            price=Decimal(240 if ticker == "6" else 260),
            volume=90000,
            asof=now,
            change_pct=0.01,
        )

    quotes = SimpleNamespace(get_price_kr=quote, get_price_us=quote)
    if market == "US":
        from trader.features.ingest import api as ingest

        symbols = [SimpleNamespace(symbol=t, exchange="NAS") for t in ("6", "7")]
        monkeypatch.setattr(ingest, "load_universe", lambda: SimpleNamespace(us=symbols))
    account_port = _MonitorPort([account], ctx.brokers, quotes)
    monkeypatch.setattr(account_port, "holiday_fn", lambda: lambda m, d: False)
    deps = _monitor_deps(settings, account_port, now)
    deps.dry_run = dry
    deps.ports.update({"evaluation": port, "regime": ports["regime"]})
    for name in ("_hedge_if_due", "_cash_park_if_due"):
        monkeypatch.setattr(jobs, name, lambda *_: None)
    monkeypatch.setattr(jobs, "_reprice_if_due", lambda *_: {"skipped": "생략"})
    output = jobs.monitor_body(deps, SimpleNamespace(market=market))
    orders = ctx.brokers[account.id].orders
    if dry:
        assert not orders
        return
    assert orders, output
    assert orders[0].ticker == "6"
    assert orders[0].qty == (1041 if market == "KR" else 1)
    row = conn.execute("SELECT variant,hold FROM spot_strategy_lots").fetchone()
    assert tuple(row) == ("short-half-5-pass", 5)
    assert conn.execute("SELECT COUNT(*) FROM policy_days").fetchone()[0] == 1


@pytest.mark.parametrize(
    "override", [{"variant": "mid-flat-10-pass"}, {"cap": 0.2}, {"weight": 0.1}, {"hold": 20}]
)
def test_reject_signal_exceeding_selection(env, override):
    env.signal.update(override)
    env.run()
    assert not env.broker.orders


def test_manual_only_does_not_read_legacy_context(env, monkeypatch):
    def fail(*args):
        raise AssertionError("국면·시장 AI는 읽지 않는다")

    monkeypatch.setattr(env.ctx.ports["regime"], "risk_policy", fail)
    env.run()
    assert env.broker.orders


def test_daily_claim_when_same_day_was_consumed_during_lookup(env, monkeypatch):
    def consume(*_):
        control.set_flag(env.conn, "spot_strategy_run:KR:paper-main", D.isoformat())
        return env.signal

    monkeypatch.setattr(env.ctx.ports["evaluation"], "strategy_signal", consume)
    env.run()
    assert not env.broker.orders


def test_pending_ranking_shows_basis_even_after_bind(env):
    from trader.features.spot import approvals

    env.ctx.policy = lambda *_: ("approve", None)
    env.run()
    row = approvals.list_rows(env.conn, [env.a], status="pending")[0]
    assert "합성 근거" in row["summary"] and "장전 전략" in row["summary"]
    assert "5거래일" in row["summary"] and "48000" in row["summary"]
    assert executor.approve(env.ctx, row["id"])["ok"]
    assert approvals.list_rows(env.conn, [env.a], status="all")[0]["summary"] == row["summary"]


def test_hard_stop_enabled_after_claim_is_respected(env, monkeypatch):
    from trader.features.spot.strategy_trade import Entry

    save = Entry.remember

    def change(self, ctx, key):
        save(self, ctx, key)
        _manual(ctx.conn, "RISK_OFF")

    monkeypatch.setattr(Entry, "remember", change)
    env.run()
    assert not env.broker.orders
    assert not env.conn.execute("SELECT 1 FROM spot_strategy_lots").fetchone()


def test_accepted_lot_linked_before_optional_post_order_bind(env, monkeypatch):
    from trader.kernel.execution.idem import ExecKeyStore

    def broken(*a, **kw):
        raise RuntimeError("접수 후 보조 기록 실패")

    monkeypatch.setattr(ExecKeyStore, "bind", broken)
    env.run()
    assert len(env.broker.orders) == 1
    assert env.conn.execute(
        "SELECT 1 FROM spot_strategy_lots s JOIN orders o ON o.id=s.order_id "
        "WHERE o.status='accepted'"
    ).fetchone()


@pytest.mark.parametrize("status", ["unknown", "filled", "partial"])
def test_prevent_same_day_reentry_after_exit(env, status):
    from tests.features.spot.test_strategy_lots import _fill, _order

    oid = _order(env.conn, side="SELL", at=T0)
    env.conn.execute("UPDATE orders SET origin='stop',status=? WHERE id=?", (status, oid))
    if status != "unknown":
        _fill(env.conn, oid, 10 if status == "filled" else 3, at=T0, price=50000)
    env.conn.commit()
    env.run()
    assert not env.broker.orders


def test_disabled_trial_can_still_read_exact_previous_close(env, monkeypatch):
    from trader.features.evaluation.ports import EvaluationPortImpl

    e = env
    e.ctx.settings.policy_trial.enabled = False
    row = {"date": "2026-10-08", "close": 48100, "volume": 230}
    port = EvaluationPortImpl(e.ctx.settings)
    monkeypatch.setattr(port, "_latest_row", lambda *a: row)

    def read():
        return port.strategy_bar(e.conn, "KR", NOW, TICKER, e.ctx.holiday_fn)

    assert read() == {"day": "2026-10-08", "close": 48100}
    row["volume"] = 0
    assert read() is None
    row.update(date="2026-10-07", volume=310)
    assert read() is None
