"""가상 정책 실험. 네트워크·주문·실제 원장이 필요하지 않다."""

from datetime import date, timedelta

import pandas as pd
import pytest


def frame(n=23):
    return pd.DataFrame(
        [
            dict(
                date=pd.Timestamp("2026-10-01") + pd.Timedelta(days=i),
                ticker=str(t),
                market="KR",
                close=100 + i * (t + 1),
                volume=(100 + t * 100) * (t + 2 if i == 20 else 1),
                atr_14=3.0,
                roe=0.1,
                sma_200=999,
            )
            for t in range(10)
            for i in range(n)
        ]
    )


def test_trial_registration_and_schema(conn, settings):
    assert not settings.policy_trial.enabled
    assert conn.execute("SELECT count(*) FROM policy_days").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM policy_reports").fetchone()[0] == 0


def test_selection_unbiased_no_future_or_bad_prices():
    from trader.features.evaluation.policy_signal import signals

    df = frame()
    days = signals(df, df)
    assert len(days) == 23
    s = days[20]
    assert s["short"] == s["mid"] == ["9", "8", "7", "6", "5"]
    assert days[19]["short"] == [] and days[19]["mid"] == []
    assert s["breadth"] == 0
    assert s["bars"]["9"]["atr"] == 3
    assert s["bars"]["9"]["close"] == 300
    assert s == signals(df[df.date < "2026-10-22"], df)[-1]
    df.loc[(df.ticker == "9") & (df.date == "2026-10-21"), "volume"] = 0
    s = signals(df, df[df.ticker != "8"])[20]
    assert "8" not in s["short"] and "9" not in s["mid"]
    assert not s["bars"]["9"]["tradable"]
    assert not set(s["short"]) & {"0", "1"}


def test_breadth_counts_all_members_before_liquidity():
    from trader.features.evaluation.policy_signal import signals

    df = frame()
    df.loc[(df.ticker < "7") & (df.date == "2026-10-21"), "close"] = 50
    assert signals(df, df)[20]["breadth"] == 0.7


def day(i, price=100, *, action="BUY", breadth=0.7, tradable=True):
    return dict(
        date=str(date(2026, 10, 1) + timedelta(days=i)),
        breadth=breadth,
        bars={"X": dict(close=price, atr=3, tradable=tradable, change=0)},
        short=["X"],
        mid=["X"],
        legacy=["X"],
        regime="bear",
        raw_bear=True,
        initial=[dict(ticker="X", horizon=h, action="BUY") for h in ["short", "mid"]],
        final=[dict(ticker="X", horizon=h, action=action) for h in ["short", "mid"]],
    )


def test_books_separate_cash_costs_reduced_and_force():
    from trader.features.evaluation.policy_sim import compare

    days = [day(0, action="HOLD"), day(1, action="HOLD")]
    result = compare(days, "KR")
    rows = {r["id"]: r for r in result["books"]}
    assert len(rows) == 22
    assert rows["short-flat-5-pass"]["positions"] == 0
    assert rows["short-flat-5-force"]["positions"] == 1
    assert rows["short-flat-5-force"]["cash_pct"] == pytest.approx(0.95, abs=0.001)
    assert rows["short-half-10-force"]["cash_pct"] == pytest.approx(0.95, abs=0.001)
    assert rows["short-flat-10-force"]["cash_pct"] == pytest.approx(0.90, abs=0.001)
    assert rows["A1"]["positions"] == rows["C1"]["positions"] == 0
    assert rows["B1"]["positions"] == 1
    assert rows["B1"]["return_pct"] < 0
    assert rows["B1"]["double_cost_return"] < rows["B1"]["return_pct"]
    assert result["controls"]
    assert result["pairs"]["short"]["selection"]["ci_low"] is None


@pytest.mark.parametrize("kind", ["failed", "missing", "blocked", "halted", "missing_atr"])
def test_no_override_on_failure(kind):
    from trader.features.evaluation.policy_sim import compare

    first, second = day(0), day(1)
    if kind == "failed":
        first.pop("final")
    if kind == "missing":
        second["bars"] = {}
    if kind == "blocked":
        first["blocked"] = True
    if kind == "halted":
        second["bars"]["X"]["tradable"] = False
    if kind == "missing_atr":
        first["bars"]["X"]["atr"] = None
    assert all(r["positions"] == 0 for r in compare([first, second], "US")["books"][6:])


def test_close_stop_and_delayed_execution_no_averaging_down():
    from trader.features.evaluation.policy_sim import compare

    days = [day(0), day(1), day(2, 93), day(3, 85, tradable=False), day(4, 80)]
    for n in [2, 3, 4]:
        r = compare(days[:n], "KR")["books"][6]
        assert r["positions"] == 1 and r["trades"] == 0
    r = compare(days, "KR")["books"][6]
    assert r["trades"] == 1 and r["positions"] == 0
    assert r["return_pct"] == pytest.approx(-0.010135)
    assert r["avg_loss"] < -0.20 and r["mdd"] <= -0.01


def test_short_expiry_and_effects():
    from trader.features.evaluation.policy_sim import compare

    days = [day(i, 100 + i, action="HOLD") for i in range(7)]
    result = compare(days, "KR")
    rows = {r["id"]: r for r in result["books"]}
    assert rows["short-flat-5-force"]["trades"] == 1
    assert rows["mid-flat-5-force"]["trades"] == 0
    assert result["pairs"]["short"]["abstention"]["n"] == 1
    assert result["pairs"]["short"]["abstention"]["missed"] > 0
    assert result["pairs"]["short"]["selection"]["mean"] == 0
    assert result["pairs"]["short"]["debate"]["n"] == 1


def test_early_exit_needs_two_distinct_recoveries():
    from trader.features.evaluation.policy_sim import compare

    days = [day(i) for i in range(4)]
    for d in days[1:]:
        d["raw_bear"] = False
    assert compare(days[:3], "KR")["books"][4]["positions"] == 0
    assert compare(days, "KR")["books"][4]["positions"] == 1


def rank_response(inputs, phase):
    rows = []
    for c in inputs["candidates"]:
        h = c["horizon"]
        pair = dict(ticker=c["ticker"], horizon=h)
        if phase == "critique":
            rows.append(dict(**pair, objection="거래대금 재확인", evidence=["price"]))
        else:
            rows.append(
                dict(
                    **pair,
                    rank=1 + sum(r["horizon"] == h for r in rows),
                    action="HOLD",
                    reason="고점 부담",
                    catalyst="실적",
                    risk="비용",
                    holding_days=4 if h == "short" else 12,
                    target=400,
                    invalidation="종가 이탈",
                    response="위험 수용",
                    gaps=["공시 없음"],
                    evidence=["price"],
                )
            )
    if phase == "critique":
        return {"rows": rows, "allocation_critique": "쏠림 재검토"}
    return {
        "rows": rows,
        "allocation": dict(
            variant="mid-flat-10-pass" if phase == "initial" else "short-half-5-pass",
            reason="단기 실적 근거",
            rebuttal="집중 위험 축소",
        ),
    }


@pytest.mark.parametrize("phase", ["initial", "critique", "final"])
def test_allocation_required_and_valid(phase):
    from trader.features.evaluation import policy_ai as ai

    inputs = {"candidates": []}
    good = rank_response(inputs, phase)
    assert ai.validate(phase, inputs, good) == []
    with pytest.raises(ValueError):
        ai.validate(phase, inputs, {"rows": []})
    if phase != "critique":
        good["allocation"]["variant"] = "short-flat-50-force"
        with pytest.raises(ValueError):
            ai.validate(phase, inputs, good)


def test_ai_payload_rank_validation_and_no_hidden_policy(conn, project):
    import json
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_ai as ai
    from trader.features.evaluation.policy_signal import signals

    df = frame()
    s = signals(df, df)[20]
    s.update(regime="bear", market_view="RISK_OFF", decision="기존 판정", score=999)
    payload = ai.payload(conn, project / "state", "KR", datetime(2026, 10, 22, tzinfo=UTC), s, df)
    raw = json.dumps(payload, ensure_ascii=False)
    for forbidden in ["regime", "RISK_OFF", "기존 판정", "score", "sma_200", "breadth", "rank"]:
        assert forbidden not in raw
    assert len(payload["candidates"]) == 10
    good = rank_response(payload, "final")
    validated = ai.validate("final", payload, good)
    assert [r["rank"] for r in validated if r["horizon"] == "short"] == list(range(1, 6))
    for change in [
        dict(ticker="fake"),
        dict(rank=11),
        dict(evidence=["unseen"]),
        dict(holding_days=1),
    ]:
        bad = rank_response(payload, "final")
        bad["rows"][0].update(change)
        with pytest.raises(ValueError):
            ai.validate("final", payload, bad)
    with pytest.raises(ValueError):
        ai.validate("final", payload, {"rows": good["rows"][:-1]})


def test_ai_once_per_day_and_checkpoint_recovery(conn, settings, project):
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_trial as trial
    from trader.features.evaluation.policy_signal import signals

    df = frame()
    s = signals(df, df)[20]
    s.update(legacy=[], regime="bear")

    def clock():
        return datetime(2026, 10, 21, 22, tzinfo=UTC)

    seen = []

    def ask(phase, inputs):
        seen.append(phase)
        if phase in ("critique", "final"):
            assert inputs["allocation_initial"]["variant"] == "mid-flat-10-pass"
        if phase == "final":
            assert inputs["allocation_critique"] == "쏠림 재검토"
        if len(seen) == 2:
            raise ValueError("의도한 중단")
        return rank_response(inputs, phase)

    def run():
        return trial.record(
            conn, settings, "KR", s, df, state=project / "state", now=clock, ask=ask
        )

    assert "error" in run()
    assert run()["status"] == "ok"
    assert run()["skipped"]
    assert seen == ["initial", "critique", "critique", "final"]
    data = trial.report(conn, "KR")
    assert len(data["books"]) == 22 and len(data["recent"][0]["final"]) == 10
    assert data["recent"][0]["status"] == "ok"
    assert data["recent"][0]["allocation"]["variant"] == "short-half-5-pass"
    assert data["recent"][0]["allocation_initial"]["variant"] == "mid-flat-10-pass"
    assert data["recent"][0]["allocation_critique"] == "쏠림 재검토"
    assert set(data["recent"][0]["timings"]) == {"initial", "critique", "final"}
    for table in [
        "orders",
        "approvals",
        "decisions",
        "fills",
        "account_modes",
        "shadow_portfolios",
    ]:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_quant_history_separates_pit_and_does_not_write(conn, project, monkeypatch, settings):
    from trader.features.evaluation import policy_trial as trial
    from trader.features.ml import api

    df = frame(60)
    df["date"] -= pd.DateOffset(years=6)
    monkeypatch.setattr(api, "load_all", lambda *a, **kw: df)
    api.pit_record(conn, market="KR", tickers=list("0123456789"), day=date(2020, 10, 30))
    r = trial.history(conn, project / "state", "KR", settings.risk)
    assert r["pit_since"] == "2020-10-30"
    assert r["exploratory"]["days"] == 29 and r["pit"]["days"] == 31
    assert not r["pit"]["books"] and len(r["pit"]["controls"]) == 4
    assert conn.execute("SELECT count(*) FROM policy_days").fetchone()[0] == 0


def test_policy_no_job_when_disabled(settings):
    from trader.features.evaluation.feature import FEATURE

    job = next(j for j in FEATURE.jobs if j.kind == "policy_trial")
    assert not job.enabled(settings)
    settings.policy_trial.enabled = True
    assert job.enabled(settings)


def test_alerts_and_legacy_have_no_influence_on_new_picks(conn, project, settings):
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_trial as trial
    from trader.kernel.session import run_store

    f = day(0)
    d = run_store.market_dir(date(2026, 10, 1), "KR", project / "state", create=True)
    run_store.write_checkpoint(d, "_scan", {"candidates": [{"ticker": "X", "score": 1}]})
    j = {
        "regime": {"state": "bear", "count": 1},
        "index": {"closes": [{"date": "2026-09-01", "close": 1} for _ in range(11)]},
    }
    run_store.write_checkpoint(d, "_market_inputs", run_store.checkpoint_payload(j))
    f["bars"]["X"]["ret10"] = 0.2
    trial.legacy(conn, settings, project / "state", "KR", f)
    assert f["legacy"] == []  # 지수 날짜 중복은 계산 금지
    assert f["short"] == ["X"]
    for i, row in enumerate(j["index"]["closes"]):
        row["date"] = f"2026-09-{i + 1:02d}"
    j["index"]["closes"][-1]["date"] = "2026-10-01"
    run_store.write_checkpoint(d, "_market_inputs", run_store.checkpoint_payload(j))
    trial.legacy(conn, settings, project / "state", "KR", f)
    assert f["legacy"] == ["X"] and f["regime"] == "bear" and f["raw_bear"] is False
    assert trial.previous("US", datetime(2026, 10, 5, 12, tzinfo=UTC), lambda m, d: False) == date(
        2026, 10, 2
    )


def test_telemetry_does_not_count_restarted_runs_as_success(conn):
    from datetime import UTC, datetime

    from trader.features.evaluation.policy_trial import telemetry

    now = datetime.now(UTC)
    for status in ["error", "ok", "running"]:
        conn.execute(
            "INSERT INTO runs(kind,market,started_at,status) VALUES('analyze','KR',?,?)",
            (now.isoformat(), status),
        )
    conn.commit()
    stages = telemetry(conn, "KR", now)
    r = next(r for r in stages if r["stage"] == "analyze")
    assert r["count"] == 2 and r["failure_rate"] == 0.5


def test_no_retroactive_veto_and_no_empty_market_impact():
    from trader.features.evaluation.policy_sim import compare

    days = [day(i, breadth=0.6) for i in range(24)]
    days[1].update(blocked=True, short=[], mid=[], final=[])
    r = compare(days, "KR")
    assert r["books"][6]["fills"][0]["date"] == days[1]["date"]
    assert r["books"][6]["invested_return"] < 0
    assert r["pairs"]["short"]["market"]["5-pass"]["n"] == 0
    assert r["pairs"]["short"]["market"]["5-pass"]["ci_low"] is None


def test_split_and_delayed_pair():
    from trader.features.evaluation.policy_sim import compare

    days = [day(i, 100 if i < 2 else 50) for i in range(8)]
    days[2]["bars"]["X"]["adjustment"] = 0.5
    days[6]["bars"]["X"]["tradable"] = False
    days[7]["bars"]["X"]["close"] = 51
    for d in days[1:]:
        d["final"] = []
    result = compare(days, "US")
    book = result["books"][6]
    assert book["fills"][1]["date"] == days[-1]["date"]
    assert book["fills"][1]["reason"] == "expiry"
    assert book["fills"][1]["qty"] == 2 * book["fills"][0]["qty"]
    assert book["return_pct"] > 0
    assert result["pairs"]["short"]["selection"]["n"] == 1
    assert compare(days[:-1], "US")["pairs"]["short"]["pending"] == 1
    assert result["pairs"]["short"]["market"]["5-pass"]["n"] == 1


def test_publish_does_not_hold_operational_db_and_rebuild_after_failure(
    conn, project, settings, monkeypatch
):
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_trial as trial

    df = frame()
    d = trial.signals(df, df)[20]

    def run():
        return trial.record(
            conn,
            settings,
            "KR",
            d,
            df,
            state=project / "state",
            now=lambda: datetime(2026, 10, 21, 22, tzinfo=UTC),
            ask=lambda phase, inputs: rank_response(inputs, phase),
        )

    original = trial.compare

    def crash(*a, **kw):
        assert not conn.in_transaction
        raise RuntimeError("발행 중단")

    monkeypatch.setattr(trial, "compare", crash)
    with pytest.raises(RuntimeError, match="발행 중단"):
        run()
    assert conn.execute("SELECT status FROM policy_days").fetchone()[0] == "ok"
    monkeypatch.setattr(trial, "compare", original)
    assert run()["skipped"]
    assert trial.report(conn, "KR")["days"] == 1
    version = trial.version(settings, "KR")
    settings.risk.stop_loss_pct = -0.01
    assert version != trial.version(settings, "KR")


def test_completeness_and_adjustment_on_forward_snapshot(conn):
    from trader.features.evaluation import policy_trial as trial
    from trader.features.ml import api

    d = day(0)
    api.pit_record(conn, market="KR", tickers=["X", "Y"], day=date.fromisoformat(d["date"]))
    assert not trial.complete(conn, "KR", d, ())
    assert trial.complete(conn, "KR", d, ("Y",))
    prior = day(0, 200)
    revised = day(0, 100)
    today = day(1, 99)
    trial.adjust(prior, revised, today)
    assert today["bars"]["X"]["adjustment"] == 0.5


def test_forced_hold_without_target_is_not_mandatory():
    from trader.features.evaluation.policy_sim import compare

    days = [day(0, action="HOLD"), day(1)]
    for row in days[0]["final"]:
        row["target"] = None
    assert compare(days, "KR")["books"][7]["positions"] == 0


def test_strict_data_gap_in_debate_does_not_buy(conn, settings, project):
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_trial as trial

    d = day(0)
    d["short"] = d["mid"] = []
    result = trial.record(
        conn,
        settings,
        "KR",
        d,
        frame(),
        state=project / "state",
        now=lambda: datetime(2026, 10, 1, 22, tzinfo=UTC),
        ask=lambda *_: pytest.fail("호출 불가"),
    )
    assert result["candidates"] == 0
    assert trial.report(conn, "KR")["recent"][0]["final"] == []


def test_policy_schedules_have_one_bounded_recovery(settings, project):
    from types import SimpleNamespace

    from trader.features.evaluation.feature import FEATURE
    from trader.kernel.cli.boot import build_registry
    from trader.kernel.config.loader import load
    from trader.kernel.daemon.jobs import build
    from trader.kernel.registry import discover

    schedule = load(
        "schedule", build_registry(discover()), path=project / "config" / "schedule.yaml"
    )
    settings.policy_trial.enabled = True
    rows = build(
        [FEATURE],
        schedule=schedule,
        settings=settings,
        markets=["KR", "US"],
        ctx=SimpleNamespace(gates={"session": True, "market": True}),
    )
    assert [j.id for j in rows if j.kind == "policy_trial"] == [
        "kr_policy_trial",
        "kr_policy_trial_1",
        "us_policy_trial",
        "us_policy_trial_1",
    ]


def test_forward_end_to_end_with_synthetic_prices_only(conn, project, settings, monkeypatch):
    from datetime import UTC, datetime
    from threading import Event
    from types import SimpleNamespace

    from trader.features.evaluation import policy_trial as t
    from trader.kernel.ledger import db

    prices = frame(21)
    prices["date"] = prices.date.map(
        dict(
            zip(
                sorted(prices.date.unique()),
                pd.bdate_range(end="2026-10-21", periods=21),
                strict=True,
            )
        )
    )
    clock = datetime(2026, 10, 21, 22, tzinfo=UTC)
    t.ml.pit_record(conn, market="KR", tickers=list("0123456789"), day=date(2026, 10, 21))
    monkeypatch.setattr(
        t.ml, "load_all", lambda *a, **kw: prices[prices.date <= pd.Timestamp(kw["until"])]
    )
    monkeypatch.setattr(t.runner, "is_fake", lambda: False)
    settings.policy_trial.enabled = True
    seen = []

    def fake_ask(_conn, _settings, phase, inputs, **kw):
        seen.append(phase)
        return rank_response(inputs, phase)

    monkeypatch.setattr(t.policy_ai, "ask", fake_ask)
    deps = SimpleNamespace(
        now=lambda: clock,
        state=project / "state",
        settings=settings,
        ports={"accounts": SimpleNamespace(holiday_fn=lambda: lambda *_: False)},
        stop_event=Event(),
        conn_factory=db.connect,
    )
    job = SimpleNamespace(market="KR")
    assert t.body(deps, job)["status"] == "ok"
    assert t.body(deps, job)["skipped"]
    assert seen == ["initial", "critique", "final"]
    assert t.report(conn, "KR")["recent"][0]["date"] == "2026-10-21"
    assert not conn.execute("SELECT 1 FROM orders").fetchone()


def test_rank_adapters_are_tool_free_and_mark_purpose(conn, settings, monkeypatch):
    import json
    from contextlib import contextmanager
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trader.features.evaluation import policy_ai as ai

    monkeypatch.setattr(ai.research_policy, "configured", lambda *a: (True, "yaml"))
    monkeypatch.setattr(ai.usage, "allowance", lambda *a, **kw: (True, None))

    def ask(*a, **kw):
        assert kw["market"] == "US"
        return ai.Ranking(**rank_response({"candidates": []}, "initial"))

    monkeypatch.setattr(ai.quick, "ask_json", ask)

    @contextmanager
    def call(*a, **kw):
        assert kw["purpose"] == "policy"
        yield SimpleNamespace(read_usage=lambda *_: None)

    monkeypatch.setattr(ai.codex, "document_call", call)
    monkeypatch.setattr(ai.codex, "find_codex", lambda *_: "mock")

    def isolated(_binary, spec, out, _cfg, _prompt, **kw):
        assert kw["chatgpt_only"]
        assert not json.loads(spec.read_text())["additionalProperties"]
        out.write_text(json.dumps(rank_response({"candidates": []}, "critique")))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(ai.codex, "execute_isolated", isolated)
    for phase in ("initial", "critique", "final"):
        assert ai.ask(
            conn,
            settings,
            phase,
            dict(candidates=[], market="US"),
            cancel=None,
            now=lambda: datetime.now(UTC),
        ) == rank_response({"candidates": []}, "critique" if phase == "critique" else "initial")


def test_stage_latency_from_real_agent_calls(conn):
    from datetime import UTC, datetime

    from trader.features.evaluation.policy_trial import telemetry

    now = datetime.now(UTC)
    conn.execute(
        "INSERT INTO agent_calls(agent,market,created_at,status,duration_ms) "
        "VALUES ('analyst','KR',?,'ok',1500)",
        (now.isoformat(),),
    )
    conn.commit()
    assert telemetry(conn, "KR", now)[0]["p50_s"] == 1.5
    assert telemetry(conn, "US", now) == []


def test_gap_repair_reuses_only_missing_prices_without_future_data():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trader.features.evaluation.policy_signal import repair_window, signals
    from trader.kernel.broker.models import Candle

    df = frame()
    day = date(2026, 10, 21)
    df = df[(df.date <= str(day)) & ~((df.date == "2026-10-07") & (df.ticker == "9"))]
    calls = []

    def fetch(ticker, days):
        calls.append(ticker)
        return [
            Candle(
                date=date(2026, 10, 1) + timedelta(days=i),
                open=100,
                high=400,
                low=70,
                close=100 + i * 10,
                volume=1000,
            )
            for i in range(22)
        ]

    def run(cache):
        return repair_window(
            df,
            "KR",
            day,
            set("0123456789"),
            lambda: SimpleNamespace(get_daily_kr=fetch),
            now=datetime(2026, 10, 21, 22, tzinfo=UTC),
            cache=cache,
        )

    patched, rows, missing = run([])
    assert not missing and len(rows) == 1 and len(df) == 209
    assert calls == ["9"]
    assert patched.date.max().date() == day
    assert signals(patched, patched)[-1]["short"][0] == "9"
    assert len(run(rows)[0]) == 210 and calls == ["9"]


def test_unavailable_history_does_not_turn_into_a_zero_signal():
    from datetime import UTC, datetime

    from trader.features.evaluation.policy_signal import repair_window

    df = frame(21)
    df = df[(df.date != "2026-10-10") | (df.ticker == "0")]
    _, rows, missing = repair_window(
        df,
        "US",
        date(2026, 10, 21),
        {"1", "2"},
        lambda: None,
        now=datetime(2026, 10, 22, 12, tzinfo=UTC),
        cache=[],
    )
    assert missing == ["1", "2"] and not rows


def test_policy_retry_does_not_reopen_frozen_window(conn, project, settings, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trader.features.evaluation import policy_trial as t
    from trader.kernel.ledger import db

    stamp = datetime(2026, 10, 21, 22, tzinfo=UTC)
    df = frame()
    d = t.signals(df, df)[20]
    t.record(
        conn,
        settings,
        "KR",
        d,
        df,
        state=project / "state",
        now=lambda: stamp,
        ask=lambda phase, inputs: rank_response(inputs, phase),
    )
    settings.policy_trial.enabled = True
    monkeypatch.setattr(t.runner, "is_fake", lambda: False)
    monkeypatch.setattr(t.ml, "load_all", lambda *a, **kw: pytest.fail("중복 분석 전 시세 조회"))
    deps = SimpleNamespace(
        settings=settings,
        state=project / "state",
        conn_factory=db.connect,
        now=lambda: stamp,
        ports={"accounts": SimpleNamespace(holiday_fn=lambda: lambda *_: False)},
    )
    assert t.body(deps, SimpleNamespace(market="KR"))["skipped"]


def test_us_gap_uses_registered_exchange_and_preserves_other_fields(monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trader.features.evaluation.policy_signal import repair_window
    from trader.features.ingest import api
    from trader.kernel.broker.models import Candle

    df = frame(21)
    df["market"] = "US"
    mask = (df.ticker == "1") & (df.date == "2026-10-20")
    df.loc[mask, "volume"] = float("nan")
    calls = []

    def fetch(t, exchange, days):
        calls.append((t, exchange))
        return [
            Candle(
                date=date(2026, 10, 1) + timedelta(days=i),
                open=100,
                high=170,
                low=80,
                close=100 + i * 2,
                volume=200,
            )
            for i in range(22)
        ]

    monkeypatch.setattr(
        api,
        "load_universe",
        lambda: SimpleNamespace(us=[SimpleNamespace(symbol="1", exchange="NYS")]),
    )
    out, patches, missing = repair_window(
        df,
        "US",
        date(2026, 10, 21),
        {"1"},
        lambda: SimpleNamespace(get_daily_us=fetch),
        now=datetime(2026, 10, 22, 12, tzinfo=UTC),
        cache=[],
    )
    assert not missing and len(patches) == 1 and calls == [("1", "NYS")]
    row = out[(out.ticker == "1") & (out.date == "2026-10-20")].iloc[0]
    assert row.roe == 0.1 and row.volume == 200 and row.close == 138


def test_signal_window_can_send_missing_volume_outside_20_days(conn, project):
    import json
    from datetime import UTC, datetime

    from trader.features.evaluation.policy_ai import payload
    from trader.features.evaluation.policy_signal import signals

    df = frame(21)
    df.loc[(df.ticker == "9") & (df.date == "2026-10-01"), "volume"] = float("nan")
    result = signals(df, df)[-1]
    assert "9" in result["mid"]
    request = payload(conn, project / "state", "KR", datetime(2026, 10, 22, tzinfo=UTC), result, df)
    json.dumps(request, allow_nan=False)


def test_reopened_split_after_missing_days_applied_once():
    from trader.features.evaluation import policy_trial as t

    first = day(0, 200)
    suspended = day(1)
    suspended["bars"] = {}
    t.adjust(first, day(0, 200), suspended)
    reopened = day(2, 41)
    t.adjust(suspended, suspended, reopened, history={"2026-10-01": day(0, 40)})
    assert reopened["bars"]["X"]["adjustment"] == 0.2
    after = day(3, 42)
    t.adjust(reopened, reopened, after)
    assert "adjustment" not in after["bars"]["X"]


def test_whole_session_gap_does_not_delay_virtual_entry(conn, project, settings, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from trader.features.evaluation import policy_trial as t
    from trader.kernel.ledger import db

    prices = frame(30)
    prices["date"] = prices.date.map(
        dict(
            zip(
                sorted(prices.date.unique()),
                pd.bdate_range(end="2026-10-21", periods=30),
                strict=True,
            )
        )
    )
    prices = prices[prices.date != "2026-10-20"]
    t.ml.pit_record(conn, market="KR", tickers=list("0123456789"), day=date(2026, 10, 21))
    monkeypatch.setattr(t.ml, "load_all", lambda *a, **kw: prices)
    monkeypatch.setattr(t.runner, "is_fake", lambda: False)
    monkeypatch.setattr(t.policy_ai, "ask", lambda *a, **kw: pytest.fail("불완전 거래일 분석"))
    settings.policy_trial.enabled = True
    deps = SimpleNamespace(
        settings=settings,
        state=project / "state",
        conn_factory=db.connect,
        now=lambda: datetime(2026, 10, 21, 22, tzinfo=UTC),
        ports={
            "accounts": SimpleNamespace(
                holiday_fn=lambda: lambda *_: False, market_client=lambda: None
            )
        },
    )
    assert "거래일" in t.body(deps, SimpleNamespace(market="KR"))["error"]
    assert conn.execute("SELECT COUNT(*) FROM policy_days").fetchone()[0] == 0


def test_killswitch_during_debate_can_only_reduce_risk(conn, project, settings, monkeypatch):
    import json
    from datetime import UTC, datetime

    from trader.features.evaluation import policy_trial as t

    df = frame()
    snapshot = t.signals(df, df)[20]

    def ask(phase, inputs):
        if phase == "final":
            monkeypatch.setattr(t.regime, "killswitch_reason", lambda *_: "위험")
        return rank_response(inputs, phase)

    result = t.record(
        conn,
        settings,
        "KR",
        snapshot,
        df,
        state=project / "state",
        now=lambda: datetime(2026, 10, 21, 22, tzinfo=UTC),
        ask=ask,
    )
    assert result["status"] == "ok"
    assert json.loads(conn.execute("SELECT frame FROM policy_days").fetchone()[0])["blocked"]


@pytest.mark.parametrize(("horizon", "days", "minimum"), [("short", 5, 20), ("mid", 20, 40)])
def test_paired_intervals_require_maturity_and_two_blocks(horizon, days, minimum):
    from trader.features.evaluation.policy_sim import compare

    frames = [day(i, 100 + i) for i in range(days + minimum + 1)]
    for d in frames:
        d["bars"]["Y"] = dict(close=100, atr=3, change=0, tradable=True)
        d[horizon] = ["Y", "X"]
    few = compare(frames[:-1], "KR")["pairs"][horizon]["selection"]
    assert few["n"] == minimum - 1 and few["ci_low"] is None
    enough = compare(frames, "KR")["pairs"][horizon]["selection"]
    assert enough["n"] == minimum and 0 < enough["ci_low"] <= enough["mean"] <= enough["ci_high"]


def test_calendar_handles_holiday_and_prior_gap():
    from trader.features.evaluation import policy_trial as t

    days = t._sessions("US", date(2026, 11, 30), date(2026, 10, 1), lambda *_: False, set())
    assert date(2026, 11, 26) not in days
    assert days[0] == date(2026, 10, 2) and days[-1] == date(2026, 11, 30)
