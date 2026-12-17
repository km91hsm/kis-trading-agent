"""시장 세션 묶음(regime/market_view): 입력 조립·세션 1회·오늘 제안 읽기·적중률 복기.

옛 `tests/orchestrator/test_market_view.py` 12건 이식. 바뀐 것은 플랜 「바꾸는 옛 단언」 표의
조립 방식(`LaneContext`·`settings` fixture·`make_account`·커널 `run_session` 시그니처·
`MARKET_AGENTS` 새 이름·세이브티커 fixture 경로)뿐이다."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.features.accounts.conftest import make_account
from trader.features.regime import inputs, market_view
from trader.features.regime import regime as regime_mod
from trader.features.regime.session_kinds import MARKET, MARKET_AGENTS, agents_for_runner
from trader.features.regime.settings import HedgeCfg
from trader.kernel.broker.models import Candle
from trader.kernel.lane.types import LaneContext
from trader.kernel.ledger import control
from trader.kernel.session.run_store import market_dir, read_checkpoint
from trader.kernel.session.runner import SessionSpec, run_session

T0 = datetime(2026, 10, 9, 6, 0, tzinfo=UTC)  # 2026-10-09 15:00 KST
D = T0.date()
ST_FIXTURES = Path(__file__).parents[1] / "saveticker" / "fixtures" / "saveticker"


@pytest.fixture
def accounts():
    return [make_account("paper-main", "paper", "auto", markets=["KR", "US"])]


def _lctx(project, conn, settings, now=lambda: T0) -> LaneContext:
    return LaneContext(
        settings=settings,
        conn=conn,
        state=project / "state",
        now=now,
        dry_run=True,
        notifier=None,
        ports={},
    )


@pytest.fixture
def lctx(project, conn, settings):
    return _lctx(project, conn, settings)


class _Market:
    def get_daily_kr(self, ticker, days=260):
        return [
            Candle(
                date=D - timedelta(days=i),
                open=Decimal(100),
                high=Decimal(101),
                low=Decimal(99),
                close=Decimal(100 - i),
                volume=1,
            )
            for i in range(5, -1, -1)
        ]


@pytest.mark.parametrize(
    ("asof", "expected"),
    [
        ("2026-10-09T21:25:00+09:00", "2026-10-08"),  # 뉴욕 장전
        ("2026-10-10T00:35:00+09:00", "2026-10-08"),  # KST 자정 뒤에도 뉴욕 장중
        ("2026-10-10T05:05:00+09:00", "2026-10-09"),  # 마감 뒤
    ],
)
def test_us_market_inputs_and_quant_use_completed_local_candles(lctx, asof, expected):
    class Market(_Market):
        def get_daily_us(self, ticker, exchange, days):
            rows = self.get_daily_kr(ticker, days)
            rows[-1] = rows[-1].model_copy(update={"high": 777, "low": 1})
            return [*rows, rows[-1].model_copy(update={"date": D + timedelta(days=1)})]

    now = datetime.fromisoformat(asof)
    client = Market()
    quant = inputs.proxy_candles(client, "US", lctx.settings.hedge, now=now)
    result = market_view.build_inputs(lctx, market="US", today=D, asof=now, market_client=client)
    index = result["index"]
    assert index["closes"][-1]["date"] == quant[-1].date.isoformat() == expected
    assert (index["high_60"], index["low_60"]) == (
        ("777", "1") if expected == "2026-10-09" else ("101", "99")
    )


def test_build_inputs_prefers_news_store_over_google(lctx, conn, respx_mock):
    """저장소에 최근 뉴스가 있으면 구글 질의를 부르지 않고 태그 종목까지 싣는다 (Phase 19)."""
    import httpx

    from trader.features.ingest import api as ingest

    route = respx_mock.get(url__startswith="https://news.google.com").mock(
        return_value=httpx.Response(500)
    )
    ingest.insert_items(
        conn,
        [
            {
                "title": "코스피 급락",
                "url": "https://a/1",
                "summary": "삼성전자 약세",
                "published_at": (T0 - timedelta(hours=3)).isoformat(),
                "received_at": (T0 - timedelta(hours=3)).isoformat(),
            }
        ],
        market="KR",
        source="google_rss",
        query="증시",
        lang="ko",
        names={"005930": "삼성전자"},
    )
    inp = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    assert [n["title"] for n in inp["macro_news"]] == ["코스피 급락"]
    assert inp["macro_news"][0]["tickers"] == ["005930"]
    assert route.call_count == 0 and "macro_news" not in inp["errors"]


def test_build_inputs_collects_regime_index_and_notes(lctx, conn, accounts):
    control.set_flag(
        conn,
        "regime:KR",
        {"state": "bear", "count": 2, "signals": {"ma_below": True, "close": 95.0}},
    )
    inp = market_view.build_inputs(
        lctx, market="KR", today=D, asof=T0, market_client=_Market(), accounts=accounts
    )
    assert inp["regime"]["state"] == "bear" and inp["regime"]["values"]["close"] == 95.0
    assert inp["index"]["symbol"] == "069500" and len(inp["index"]["closes"]) == 5
    assert inp["proxy"] == "KOSPI200" and inp["hedge"]["max_weight_pct"] == 0.2
    assert inp["market_notes"] == [] and isinstance(inp["errors"], dict)
    p = market_view.save_inputs(inp, market="KR", today=D, state=None)
    assert p.name == "_market_inputs.json"
    assert read_checkpoint(market_dir(D, "KR"), "_market_inputs")["data"]["market"] == "KR"


def test_run_market_view_fake_bear_gives_risk_off(lctx, conn, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE", "1")
    control.set_flag(conn, "regime:KR", {"state": "bear", "count": 3, "signals": {}})
    inp = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    out = market_view.run_market_view(lctx, market="KR", date=D, inputs=inp, cap_hit=False)
    assert out["view"]["stance"] == "RISK_OFF" and out["view"]["hedge_weight"] == 0.1
    assert out["session"]["ok"] and out["session"]["fake"]
    run = conn.execute("SELECT kind, status FROM runs").fetchone()
    assert (run["kind"], run["status"]) == ("market", "ok")
    assert market_view.load_view(conn, "KR", D)["stance"] == "RISK_OFF"
    assert market_view.load_view(conn, "KR", D.replace(day=D.day + 1)) is None


def test_run_market_view_skips_on_cap_or_disabled(project, lctx, conn, settings, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE", "1")
    inp = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    out = market_view.run_market_view(lctx, market="KR", date=D, inputs=inp, cap_hit=True)
    assert out["skipped"] == "세션 상한" and out["view"] is None
    s = settings.model_copy(update={"hedge": HedgeCfg(market_session=False)})
    out2 = market_view.run_market_view(
        _lctx(project, conn, s), market="KR", date=D, inputs=inp, cap_hit=False
    )
    assert "market_session" in out2["skipped"]
    assert conn.execute("SELECT COUNT(*) FROM agent_calls").fetchone()[0] == 0


def test_market_session_uses_market_agents(lctx, conn, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    inp = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    market_view.save_inputs(inp, market="KR", today=D, state=None)
    seen = {}

    def runner(cmd, **kw):
        seen["agents"] = json.loads((Path(kw["cwd"]) / "agents.json").read_text(encoding="utf-8"))
        seen["stdin"] = json.loads(kw["input"])
        MARKET.fake(lctx, SessionSpec(market="KR", date=D, tickers=[], kind="market"))
        from subprocess import CompletedProcess

        return CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                {"type": "result", "is_error": False, "result": "{}", "total_cost_usd": 0.1}
            ),
            stderr="",
        )

    res = run_session(
        SessionSpec(market="KR", date=D, tickers=[], dry_run=True, asof=T0, kind="market"),
        MARKET,
        lctx,
        agents=agents_for_runner(),
        runner=runner,
        claude_bin=Path("/x/claude"),
    )
    assert res.ok
    assert set(seen["agents"]) == set(MARKET_AGENTS)
    assert seen["stdin"]["kind"] == "market" and seen["stdin"]["market"] == "KR"
    assert conn.execute("SELECT kind FROM runs").fetchone()["kind"] == "market"


def test_clamp_weight():
    cfg = HedgeCfg(min_weight_pct=0.05, max_weight_pct=0.2)
    assert market_view.clamp_weight(None, cfg) == 0.2
    assert market_view.clamp_weight({"hedge_weight": 0.12}, cfg) == 0.12
    assert market_view.clamp_weight({"hedge_weight": 0.01}, cfg) == 0.05
    assert market_view.clamp_weight({"hedge_weight": 0.25}, cfg) == 0.2
    with pytest.raises(ValueError):
        HedgeCfg(min_weight_pct=0.3, max_weight_pct=0.2)


def test_build_inputs_without_regime_or_client_is_empty_but_ok(project, conn, settings):
    asof = datetime(2026, 10, 24, 12, tzinfo=UTC)
    inp = market_view.build_inputs(_lctx(project, conn, settings), market="US", today=D, asof=asof)
    assert inp["regime"]["state"] is None and inp["index"]["closes"] == []
    assert inp["proxy"] == "SPX"


# --- 보완: 제안 적중률 복기·시장 세션 상한 ------------------------------------------


def _record(conn, d, stance, horizon=3, market="KR"):
    market_view.record_view(
        conn,
        today=d,
        market=market,
        view={"stance": stance, "hedge_weight": 0.1, "horizon_days": horizon, "confidence": 0.6},
    )


def test_record_and_mature_views_scores_direction(conn):
    d0 = D
    _record(conn, d0, "RISK_OFF")
    _record(conn, d0 + timedelta(days=1), "RISK_ON")
    _record(conn, d0 + timedelta(days=2), "NEUTRAL")
    _record(conn, d0 + timedelta(days=3), "RISK_OFF")  # 만기 전
    _record(conn, d0, "RISK_OFF")  # 같은 날 재제출 → 덮어쓰기(행 1개)
    assert conn.execute("SELECT COUNT(*) FROM market_views").fetchone()[0] == 4
    # 종가: 100, 99, 98, 97, 96.5, 96.3 (하락 지속)
    closes = [100, 99, 98, 97, 96.5, 96.3]
    candles = [(d0 + timedelta(days=i), Decimal(str(c))) for i, c in enumerate(closes)]
    n = market_view.mature_views(conn, "KR", today=d0 + timedelta(days=5), candles=candles)
    assert n == 3  # 마지막 제안은 만기 봉(d0+6)이 없어 미채점
    rows = {
        r["date"]: dict(r)
        for r in conn.execute("SELECT date, hit, index_return FROM market_views ORDER BY date")
    }
    assert rows[d0.isoformat()]["hit"] == 1  # RISK_OFF ∧ 하락
    assert rows[(d0 + timedelta(days=1)).isoformat()]["hit"] == 0  # RISK_ON ∧ 하락
    assert rows[(d0 + timedelta(days=2)).isoformat()]["hit"] == 1  # NEUTRAL ∧ |−1.7%| ≤ 2%
    assert rows[(d0 + timedelta(days=3)).isoformat()]["hit"] is None
    sc = market_view.scorecard(conn, "KR")
    assert sc["n"] == 4 and sc["matured"] == 3 and sc["hits"] == 2
    assert abs(sc["hit_rate"] - 2 / 3) < 1e-9
    assert sc["by_stance"]["RISK_OFF"]["matured"] == 1 and sc["by_stance"]["RISK_OFF"]["hits"] == 1
    assert sc["by_stance"]["RISK_ON"]["avg_return"] < 0
    # 다시 돌려도 채점된 행은 건드리지 않는다
    assert market_view.mature_views(conn, "KR", today=d0 + timedelta(days=5), candles=candles) == 0
    assert market_view.scorecard(conn, "US")["n"] == 0


def test_mature_views_does_not_look_into_future(conn):
    _record(conn, D, "RISK_OFF", horizon=2)
    candles = [(D + timedelta(days=i), 100 - i) for i in range(5)]
    # 만기 봉(D+2)이 today(D+1) 뒤 → 미채점, today 가 지나면 채점
    assert market_view.mature_views(conn, "KR", today=D + timedelta(days=1), candles=candles) == 0
    assert market_view.mature_views(conn, "KR", today=D + timedelta(days=2), candles=candles) == 1


def test_submit_market_view_records_ledger_row(lctx, conn, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE", "1")
    control.set_flag(conn, "regime:KR", {"state": "bear", "count": 2, "signals": {}})
    inp = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    market_view.run_market_view(lctx, market="KR", date=D, inputs=inp, cap_hit=False)
    row = conn.execute("SELECT stance, hedge_weight, date FROM market_views").fetchone()
    assert (row["stance"], row["hedge_weight"], row["date"]) == ("RISK_OFF", 0.1, D.isoformat())
    assert market_view.market_sessions_today(conn, T0) == 1
    assert market_view.market_sessions_today(None, T0) == 0


def test_regime_summary_and_status_include_scorecard(project, conn):
    assert regime_mod.summary(conn, ["KR"])[0]["scorecard"] is None
    _record(conn, D, "RISK_OFF", horizon=1)
    market_view.mature_views(
        conn, "KR", today=D + timedelta(days=2), candles=[(D, 100), (D + timedelta(days=1), 95)]
    )
    sc = regime_mod.summary(conn, ["KR"])[0]["scorecard"]
    assert sc["hits"] == 1 and sc["matured"] == 1


def test_build_inputs_includes_saveticker_snapshot_when_folder_exists(project, conn, settings):
    import shutil

    inp = market_view.build_inputs(_lctx(project, conn, settings), market="US", today=D, asof=T0)
    assert inp["saveticker"] is None
    shutil.copytree(ST_FIXTURES, project / "state" / "external" / "saveticker")
    late = T0.replace(year=2026, month=10, day=25, hour=3)
    inp = market_view.build_inputs(
        _lctx(project, conn, settings, now=lambda: late), market="US", today=D, asof=late
    )
    assert "trends" not in inp["saveticker"] and inp["saveticker"]["movers"]["gain"]
    assert inp["saveticker"]["report"]["report_date"] == "2026-10-23"
    assert "saveticker" not in inp["errors"]


def test_run_market_view_passes_cancel_to_session(lctx, conn):
    """데몬 종료 이벤트(cancel)가 세션 러너까지 간다."""
    import threading

    from trader.kernel.session.runner import SessionResult

    seen = {}

    def runner(spec, kind, ctx, **kw):
        seen.update(kw)
        return SessionResult(ok=True, session_id="s", fake=True)

    ev = threading.Event()
    market_view.run_market_view(
        lctx, market="KR", date=D, inputs={}, cap_hit=False, session_runner=runner, cancel=ev
    )
    assert seen["cancel"] is ev


def test_market_inputs_include_bounded_activity_and_quality(lctx, monkeypatch):
    from types import SimpleNamespace

    def snapshot(conn, market, *, asof):
        return {
            "source": "kis",
            "market": market,
            "currency": "KRW",
            "status": "partial",
            "received_at": asof.isoformat(),
            "stale": True,
            "source_asof": None,
            "coverage": {"complete": False},
            "basis": "unknown",
            "errors": {},
            "rankings": {
                "turnover": [{"ticker": "005930", "turnover": "100"}],
                "gain": [],
                "loss": [],
            },
        }

    lctx.ports["market_activity"] = SimpleNamespace(snapshot=snapshot)
    monkeypatch.setattr(market_view.ingest, "collect_macro", lambda *a, **k: {})
    monkeypatch.setattr(market_view.ingest, "recent", lambda *a, **k: [{"title": "시장 뉴스"}])
    out = market_view.build_inputs(lctx, market="KR", today=D, asof=T0)
    assert out["market_activity"]["rankings"]["turnover"][0]["turnover"] == "100"
    assert out["macro_news"][0]["title"] == "시장 뉴스"
    assert any("stale" in gap for gap in out["data_gaps"])


def test_generated_market_context_collects_configured_blog_for_us(lctx, monkeypatch, respx_mock):
    import httpx

    from trader.features.ingest.settings import SourcesConfig
    from trader.kernel.session.tooling import compact_context

    cfg = SourcesConfig.model_validate({"channels": {"naver_blog": ["ranto28"]}})
    monkeypatch.setattr(market_view.ingest, "load_sources", lambda: cfg)
    monkeypatch.setattr(
        market_view.ingest,
        "collect_macro",
        lambda *a, **kw: {
            "nasdaq": {
                "data": {"value": Decimal("20000.50"), "date": D.isoformat()},
                "received_at": T0.isoformat(),
                "error": None,
            }
        },
    )
    monkeypatch.setattr(market_view.ingest, "recent", lambda *a, **k: [{"title": "시장 뉴스"}])
    respx_mock.get("https://rss.blog.naver.com/ranto28.xml").respond(
        200,
        text=(
            "<rss><channel><item><title>미국 시장 의견</title>"
            "<description>달러와 미국 주식</description>"
            "<pubDate>Thu, 08 Oct 2026 10:00:00 +0900</pubDate></item></channel></rss>"
        ),
    )
    with httpx.Client() as http:
        generated = market_view.build_inputs(lctx, market="US", today=D, asof=T0, http=http)
    out = compact_context(generated)
    assert out["blog_posts"][0]["body"] == "달러와 미국 주식"
    assert out["source_coverage"]["naver_blog/ranto28"]["status"] == "present"
    assert out["macro"]["nasdaq"]["data"]["value"] == "20000.50"
