"""합성 일봉과 장전 응답으로 실제 저장·검증 경로를 거친 뒤 조회만 검사한다."""

from datetime import UTC, date, datetime

import pytest

from tests.features.evaluation.test_policy_trial import frame, rank_response
from trader.features.evaluation import policy_trial
from trader.features.evaluation.ports import EvaluationPortImpl

KR_PRE = datetime(2026, 10, 21, 22, tzinfo=UTC)
KR_NOW = datetime(2026, 10, 22, 5, tzinfo=UTC)
US_PRE = datetime(2026, 10, 22, 12, tzinfo=UTC)
US_NOW = datetime(2026, 10, 22, 19, tzinfo=UTC)


def open_day(market, day):
    return False


@pytest.fixture
def record(conn, settings, tmp_path):
    settings.policy_trial.enabled = True

    def run(market="KR", *, start=KR_PRE, breadth=0.7, fail=False):
        prices = frame(21)
        prices["market"] = market
        snapshot = policy_trial.signals(prices, prices)[-1]
        snapshot.update(
            short=["8", "7", "6", "5"],
            mid=["9"],
            breadth=breadth,
            blocked=False,
            missing_history=[],
        )

        def answer(phase, inputs):
            if fail:
                raise ValueError("판단 실패")
            data = rank_response(inputs, phase)
            if phase == "final":
                for row in data["rows"]:
                    ticker = row["ticker"]
                    if row["horizon"] == "short":
                        row.update(rank=int(ticker) - 4)
                        if ticker != "5":
                            row.update(action="BUY", reason="거래대금 증가")
            return data

        result = policy_trial.record(
            conn,
            settings,
            market,
            snapshot,
            prices,
            now=lambda: start,
            state=tmp_path,
            ask=answer,
        )
        assert ("error" in result) if fail else result["status"] == "ok"
        return EvaluationPortImpl(settings)

    return run


def test_read_only_signal_for_sixteen_variants(conn, record):
    port = record()
    conn.execute("PRAGMA query_only = ON")
    for risk, pct, weight, cap in [
        ("flat", 5, 0.05, 0.1),
        ("half", 5, 0.025, 0.1),
        ("flat", 10, 0.1, 0.2),
        ("half", 10, 0.05, 0.2),
    ]:
        for mode in ("pass", "force"):
            name = f"{risk}-{pct}-{mode}"
            short = port.strategy_signal(conn, "KR", KR_NOW, f"short-{name}", open_day)
            assert short == {
                "variant": f"short-{name}",
                "allocation_reason": "",
                "day": "2026-10-21",
                "created_at": KR_PRE.isoformat(),
                "hold": 5,
                "weight": weight,
                "cap": cap,
                "picks": [
                    dict(
                        ticker=t,
                        close=price,
                        atr=3,
                        target=400,
                        reason="거래대금 증가",
                        forced=False,
                    )
                    for t, price in (("6", 240), ("7", 260))
                ],
            }
            mid = port.strategy_signal(conn, "KR", KR_NOW, f"mid-{name}", open_day)
            assert (mid["hold"], mid["weight"], mid["cap"]) == (20, weight, cap)
            assert mid["picks"] == (
                [dict(ticker="9", close=300, atr=3, target=400, reason="고점 부담", forced=True)]
                if mode == "force"
                else []
            )
    for invalid in ("A1", "short-quant-5", "short-half-20-pass", "legacy"):
        assert port.strategy_signal(conn, "KR", KR_NOW, invalid, open_day) is None


def test_no_forced_buy_without_target(conn, record):
    port = record(breadth=0.69)
    conn.execute("UPDATE policy_days SET stages=json_set(stages,'$.final[0].target',NULL)")
    result = port.strategy_signal(conn, "KR", KR_NOW, "mid-half-5-force", open_day)
    assert result["weight"] == 0.05 and result["picks"] == []


def test_us_local_day_and_calendar(conn, record):
    port = record("US", start=US_PRE)
    name = "mid-flat-5-force"
    assert port.strategy_signal(conn, "US", US_NOW, name, open_day)["picks"][0]["ticker"] == "9"
    assert port.strategy_bar(conn, "US", US_NOW, "9", open_day) == {
        "day": "2026-10-21",
        "close": 300,
    }
    assert port.strategy_signal(conn, "KR", US_NOW, name, open_day) is None
    for closed in (date(2026, 10, 21), date(2026, 10, 22)):

        def holiday(market, day, closed=closed):
            return day == closed

        assert port.strategy_signal(conn, "US", US_NOW, name, holiday) is None
        assert port.strategy_bar(conn, "US", US_NOW, "9", holiday) is None


@pytest.mark.parametrize(
    "change",
    [
        "status='running'",
        "status='prices'",
        "status='error'",
        "version='old'",
        "created_at='2026-10-21T14:00:00+00:00'",
        "updated_at='2026-10-22T00:00:00+00:00'",
        "updated_at='2026-10-21T21:59:59+00:00'",
        "frame=json_set(frame,'$.blocked',1)",
        "frame=json_set(frame,'$.date','2026-10-20')",
        "inputs=json_set(inputs,'$.asof','2026-10-20T22:00:00+00:00')",
        "inputs=json_set(inputs,'$.market','US')",
        "inputs=json_set(inputs,'$.day','2026-10-20')",
        "inputs=json_set(inputs,'$.candidates[0].sources.price[#-1][0]',1)",
        "inputs=json_insert(inputs,'$.candidates[#]',json_extract(inputs,'$.candidates[0]'))",
        "frame=json_set(frame,'$.mid[0]','other')",
        "stages='{'",
        "stages=json_set(stages,'$.failure','final')",
        "stages=json_remove(stages,'$.initial')",
        "stages=json_remove(stages,'$.allocation_initial')",
        "stages=json_set(stages,'$.allocation_critique',' ')",
        "stages=json_remove(stages,'$.allocation.rebuttal')",
        "stages=json_set(stages,'$.allocation.variant','auto-10-force')",
        "stages=json_set(stages,'$.critique[0].evidence[0]','unknown')",
        "stages=json_set(stages,'$.final[0].rank',5)",
    ],
)
def test_incomplete_session_never_emits_signal(conn, record, change):
    port = record()
    conn.execute("UPDATE policy_days SET " + change)
    assert port.strategy_signal(conn, "KR", KR_NOW, "mid-half-10-force", open_day) is None


def test_no_buy_when_disabled_stale_or_future(conn, settings, record):
    port = record()
    for now in (KR_PRE.replace(hour=21), KR_NOW.replace(day=23), KR_NOW.replace(day=24)):
        assert port.strategy_signal(conn, "KR", now, "short-flat-5-pass", open_day) is None
        assert port.strategy_bar(conn, "KR", now, "9", open_day) is None
    settings.policy_trial.enabled = False
    assert port.strategy_signal(conn, "KR", KR_NOW, "short-flat-5-pass", open_day) is None
    assert port.strategy_bar(conn, "KR", KR_NOW, "9", open_day)["close"] == 300


@pytest.mark.parametrize(
    "path,value",
    [
        ("bars.9.locked", "true"),
        ("bars.9.halted", "true"),
        ("bars.9.tradable", "false"),
        ("bars.9.close", "0"),
        ("bars.9.atr", "null"),
        ("bars.9.atr", "-1"),
        ("bars.9.change", "null"),
        ("bars.9.change", "0.1"),
        ("missing_history", '["9"]'),
        ("breadth", "null"),
        ("breadth", "1.1"),
    ],
)
def test_force_never_overrides_bad_bar_or_missing_risk(conn, record, path, value):
    port = record()
    conn.execute("UPDATE policy_days SET frame=json_set(frame,?,json(?))", ("$." + path, value))
    result = port.strategy_signal(conn, "KR", KR_NOW, "mid-half-5-force", open_day)
    assert result is None or result["picks"] == []


def test_skip_untradable_pick_without_promoting_third_buy(conn, record):
    port = record()
    conn.execute("UPDATE policy_days SET frame=json_set(frame,'$.bars.6.halted',1)")
    result = port.strategy_signal(conn, "KR", KR_NOW, "short-flat-5-force", open_day)
    assert [p["ticker"] for p in result["picks"]] == ["7"]


def test_bar_for_non_candidate_survives_ai_failure_and_block(conn, record):
    port = record(fail=True)
    conn.execute("UPDATE policy_days SET frame=json_set(frame,'$.blocked',1)")
    assert port.strategy_signal(conn, "KR", KR_NOW, "mid-flat-5-force", open_day) is None
    assert port.strategy_bar(conn, "KR", KR_NOW, "1", open_day) == {
        "day": "2026-10-21",
        "close": 140,
    }
    assert port.strategy_bar(conn, "KR", KR_NOW, "other", open_day) is None
    conn.execute("UPDATE policy_days SET frame=json_set(frame,'$.bars.1.close',-1)")
    assert port.strategy_bar(conn, "KR", KR_NOW, "1", open_day) is None


def test_unknown_previous_holiday_cannot_authorize_reuse(conn, record):
    port = record()

    def holiday(market, day):
        return None if day == date(2026, 10, 21) else False

    assert port.strategy_bar(conn, "KR", KR_NOW, "1", holiday) is None
    assert port.strategy_signal(conn, "KR", KR_NOW, "short-flat-5-pass", holiday) is None


@pytest.mark.parametrize(
    "change",
    [
        "inputs=json_remove(inputs,'$.candidates[0].sources.price[0]')",
        "inputs=json_set(inputs,'$.candidates[0].sources.price[12][1]',NULL)",
        "frame=json_set(frame,'$.missing_history','')",
    ],
)
def test_incomplete_price_window_never_emits_signal(conn, record, change):
    port = record()
    conn.execute("UPDATE policy_days SET " + change)
    assert port.strategy_signal(conn, "KR", KR_NOW, "mid-flat-5-force", open_day) is None


def test_auto_uses_final_selection_within_each_account_limit(conn, record):
    port = record()
    conn.execute(
        "UPDATE policy_days SET stages=json_set(stages, "
        "'$.allocation.variant','mid-half-10-force','$.allocation.reason','중기 수익률 우위')"
    )
    for choice, effective, weight, cap, forced in (
        ("auto-5-pass", "mid-half-5-pass", 0.025, 0.1, False),
        ("auto-5-force", "mid-half-5-force", 0.025, 0.1, True),
        ("auto-10-pass", "mid-half-10-pass", 0.05, 0.2, False),
        ("auto-10-force", "mid-half-10-force", 0.05, 0.2, True),
    ):
        result = port.strategy_signal(conn, "KR", KR_NOW, choice, open_day)
        assert result["variant"] == effective
        assert result["allocation_reason"] == "중기 수익률 우위"
        assert (result["hold"], result["weight"], result["cap"]) == (20, weight, cap)
        assert [r["ticker"] for r in result["picks"]] == (["9"] if forced else [])
    conn.execute(
        "UPDATE policy_days SET stages=json_set(stages,'$.allocation.variant','mid-flat-5-pass')"
    )
    auto = port.strategy_signal(conn, "KR", KR_NOW, "auto-10-force", open_day)
    assert auto["variant"] == "mid-flat-5-pass" and not auto["picks"]
    direct = port.strategy_signal(conn, "KR", KR_NOW, "short-flat-10-force", open_day)
    assert direct["variant"] == "short-flat-10-force" and direct["picks"]
    conn.execute("UPDATE policy_days SET stages=json_remove(stages,'$.allocation')")
    assert port.strategy_signal(conn, "KR", KR_NOW, "auto-10-force", open_day) is None


def test_auto_without_extra_limits_matches_every_direct_variant(conn, record):
    port = record()
    for horizon in ("short", "mid"):
        for risk in ("flat", "half"):
            for pct in (5, 10):
                for mode in ("pass", "force"):
                    variant = f"{horizon}-{risk}-{pct}-{mode}"
                    conn.execute(
                        "UPDATE policy_days SET stages=json_set(stages,'$.allocation.variant',?)",
                        (variant,),
                    )
                    auto = port.strategy_signal(conn, "KR", KR_NOW, "auto-10-force", open_day)
                    direct = port.strategy_signal(conn, "KR", KR_NOW, variant, open_day)
                    assert auto["allocation_reason"] and direct["allocation_reason"] == ""
                    assert auto | {"allocation_reason": ""} == direct


def test_after_reload_check_against_current_settings(conn, record, settings):
    port = record()
    new = settings.model_copy(deep=True)
    new.risk.stop_loss_pct = -0.06
    assert port.strategy_signal(conn, "KR", KR_NOW, "auto-5-pass", open_day, new) is None
    assert port.strategy_bar(conn, "KR", KR_NOW, "6", open_day, new) is None


@pytest.mark.parametrize("value", [None, -1, 0])
def test_missing_held_close_can_recover_exact_day_but_not_known_halt(
    conn, record, monkeypatch, value
):
    port = record()
    facts = {"date": "2026-10-21", "close": 150, "volume": 540}
    monkeypatch.setattr(port, "_latest_row", lambda *a: facts)
    if value is None:
        conn.execute("UPDATE policy_days SET frame=json_remove(frame,'$.bars.1')")
    else:
        conn.execute("UPDATE policy_days SET frame=json_set(frame,'$.bars.1.close',?)", (value,))
    assert port.strategy_bar(conn, "KR", KR_NOW, "1", open_day) == {
        "day": "2026-10-21",
        "close": 150,
    }
    conn.execute("UPDATE policy_days SET frame=json_set(frame,'$.bars.1.halted',1)")
    assert port.strategy_bar(conn, "KR", KR_NOW, "1", open_day) is None
