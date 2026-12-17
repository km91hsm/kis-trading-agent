"""합성 기사 전문 분석이 실제 시장·발굴·종목 도구까지 도달하는지 검증한다."""

import json
from datetime import timedelta

import httpx
import pytest

from tests.features.ingest.helpers import T0
from tests.features.ingest.test_inputs import cfg, deps
from tests.features.scan.conftest import lane
from tests.features.scan.conftest import settings as settings
from trader.features.ingest import inputs
from trader.features.ingest import news_analysis_store as store
from trader.features.ingest.api import Universe
from trader.features.regime import market_view
from trader.features.regime import tools as market_tools
from trader.features.scan import discovery
from trader.features.scan import tools as scan_tools
from trader.features.spot import tools as spot_tools
from trader.kernel.config import Secrets

START = T0 - timedelta(days=2)


def enabled():
    config = cfg()
    config.news.fulltext_from = START
    return config


@pytest.fixture
def archive(project, monkeypatch):
    root = project / "state" / "news-fulltext"
    monkeypatch.setattr(store, "now_iso", lambda **kw: T0.isoformat(timespec="microseconds"))
    body = "독립 합성 원문. 후반 근거는 목표 수율 82%와 고객 검수 지연이다."

    def article(key, market, ticker, offset=-1, first=None):
        stamp = T0 + timedelta(hours=offset)
        return {
            "id": key,
            "title": key,
            "source": "google_rss",
            "publisher": "시험 뉴스사",
            "url": f"https://example.test/{key}",
            "received_at": stamp,
            "first_received_at": first or stamp,
            "published_at": stamp,
            "body": body + key,
            "market": market,
            "tickers": [ticker],
        }

    articles = [
        article("stock", "KR", "005930"),
        article("other", "KR", "000001"),
        article("us", "US", "ABC"),
        article("older", "KR", "005930", first=START - timedelta(seconds=1)),
    ]
    store.observe_news(root, since=START, items=articles)

    def analyze(items):
        return {
            item["id"]: {
                "tickers": item["tickers"],
                "findings": [
                    {
                        "kind": "summary",
                        "text": "합성 수율 목표 공개",
                        "tickers": item["tickers"],
                        "evidence": ["목표 수율 82%"],
                    },
                    {
                        "kind": "risk",
                        "text": "검수 지연 가능성",
                        "tickers": item["tickers"],
                        "evidence": ["고객 검수 지연"],
                    },
                    {
                        "kind": "impact",
                        "text": "별도 해외 회사 수혜",
                        "tickers": ["ZZZZ"],
                        "evidence": ["독립 합성 원문"],
                    },
                ],
            }
            for item in items
        }

    assert store.process_news(root, since=START, analyze=analyze)["status"] == "done"
    return root


def test_market_and_scout_read_independent_news_and_intraday_only_triggered_articles(
    archive,
    project,
    conn,
    settings,
    monkeypatch,
):
    config = enabled()
    monkeypatch.setattr(market_view.ingest, "load_sources", lambda: config)
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(503))) as http:
        raw = market_view.build_inputs(
            lane(conn, settings, now=T0), market="KR", today=T0.date(), asof=T0, http=http
        )
    state = project / "state"
    market_view.save_inputs(raw, market="KR", today=T0.date(), state=state)
    market = market_tools.market_bundle(
        market_tools.MarketToolContext(settings, conn, state),
        market="KR",
        date=T0.date(),
        kind="analyst",
    )["data"]

    def scout(news=None):
        discovery.build_inputs(
            conn,
            settings,
            Universe(kr=["005930"]),
            market="KR",
            today=T0.date(),
            asof=T0,
            quant_candidates=[],
            state=state,
            now=lambda: T0,
            news_cfg=config.news,
            intraday_news=news,
        )
        return scan_tools.discovery_inputs(
            scan_tools.ScanToolContext(settings, conn, state), market="KR", date=T0.date()
        )["data"]

    for view in (market, scout()):
        rows = view.get("news_evidence") or []
        assert {r["title"] for r in rows} == {"stock", "other"}
        for row in rows:
            assert row["risk"]["evidence"] == ["고객 검수 지연"] and "impact" not in row
            assert row["summary"]["text"] == "합성 수율 목표 공개"
            assert row["summary"]["tickers"] == row["tickers"]
            assert row["source"] == "시험 뉴스사" and row["source_id"].startswith("news.fulltext.")
        assert "독립 합성 원문." not in json.dumps(rows, ensure_ascii=False)
    assert [
        r["title"]
        for r in scout([{"id": 55, "title": "stock", "url": "https://example.test/stock"}])[
            "news_evidence"
        ]
    ] == ["stock"]
    assert not scout([]).get("news_evidence")


def test_news_and_sentiment_analyst_receive_only_ticker_facts_and_citable_receipt(archive, project):
    state = project / "state"
    inputs.collect_and_save(
        ticker="005930",
        market="KR",
        exchange=None,
        asof=T0,
        cfg=enabled(),
        deps=deps(),
        secrets=Secrets(),
        state=state,
    )
    for section in ("news_macro", "sentiment"):
        result = spot_tools.checkpoint_read(
            spot_tools.ToolContext(settings=None, accounts=[], state=state, now=lambda: T0),
            ticker="005930",
            market="KR",
            date=T0.date(),
            stage="00_inputs",
            section=section,
        )
        rows = result["data"]["input_context"].get("news_evidence") or []
        assert [row["title"] for row in rows] == ["stock"]
        assert rows[0]["risk"]["text"] == "검수 지연 가능성" and "impact" not in rows[0]
    receipts = list(state.glob("runs/**/input_receipts/*.json"))
    assert len(receipts) == 2
    for path in receipts:
        group = next(
            g for g in json.loads(path.read_text())["groups"] if g["id"] == "news_evidence"
        )
        assert group["refs"][0] == rows[0]["source_id"] and group["count"] == 1
        assert "고객 검수 지연" not in path.read_text()


def test_consent_disabled_or_past_session_hides_completed_articles(archive):
    config = cfg()

    def query(asof):
        data = inputs.build_inputs(
            ticker="005930",
            market="KR",
            exchange=None,
            asof=asof,
            cfg=config,
            deps=deps(),
            secrets=Secrets(),
        )
        assert data["meta"]["schema_version"] == 5
        return data["news_macro"].get("news_evidence")

    assert not query(T0)
    config.news.fulltext_from = START
    assert not query(T0 - timedelta(seconds=1))
    assert query(T0)


def test_new_stock_and_macro_rows_queued_once_before_store_merge(project, conn, monkeypatch):
    from trader.kernel.ledger import db

    config = enabled()
    config.news.enabled = True
    item = {
        "title": "수집 항목",
        "summary": "발췌뿐",
        "source": "합성 매체",
        "url": "https://example.test/new",
        "origin": "google_rss",
        "received_at": T0.isoformat(),
        "published_at": T0.isoformat(),
    }
    config.news.max_items = 1
    config.news.macro_items = 2
    from trader.features.ingest.news import MACRO_QUERIES, GoogleNewsRss, NaverNews

    def google(self, query, **kwargs):
        if query == MACRO_QUERIES["KR"]:
            return [item, {**item, "url": "https://example.test/macro"}]
        return [item]

    monkeypatch.setattr(GoogleNewsRss, "search", google)
    hidden = {**item, "url": "https://example.test/naver", "origin": "naver"}
    monkeypatch.setattr(NaverNews, "search", lambda self, query, **kw: [hidden])
    data = inputs.build_inputs(
        ticker="005930",
        market="KR",
        exchange=None,
        asof=T0,
        cfg=config,
        secrets=Secrets(NAVER_CLIENT_ID="mock", NAVER_CLIENT_SECRET="mock"),
        deps=deps(conn_factory=db.connect),
    )
    raw = data["news_macro"]["news"]["data"]
    assert len(raw["macro"]) == 2
    assert [r["url"] for r in raw["stock"]] == [item["url"]]
    pending = store.waiting_news(project / "state" / "news-fulltext", since=START, asof=T0)
    assert {p["url"] for p in pending} == {item["url"], "https://example.test/macro", hidden["url"]}
    assert all(p["tickers"] == [] for p in pending)


def test_market_fallback_news_also_reaches_future_analysis_queue(
    project, conn, settings, monkeypatch
):
    config = enabled()
    monkeypatch.setattr(market_view.ingest, "load_sources", lambda: config)
    rss = """<rss><channel><item><title>시험 시장 속보</title><link>https://example.test/market</link>
    <description>발췌</description><source>합성 발행사</source></item></channel></rss>"""
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=rss))
    ) as http:
        raw = market_view.build_inputs(
            lane(conn, settings, now=T0), market="KR", today=T0.date(), asof=T0, http=http
        )
    assert raw["macro_news"][0]["url"] == "https://example.test/market"
    pending = store.waiting_news(project / "state" / "news-fulltext", since=START, asof=T0)
    assert [row["url"] for row in pending] == ["https://example.test/market"]


def test_research_budget_prefers_article_conclusions_and_risk_over_long_raw_news_lists(archive):
    from trader.kernel.session.tooling import compact_context, shrink

    data = inputs.build_inputs(
        ticker="005930",
        market="KR",
        exchange=None,
        asof=T0,
        cfg=enabled(),
        deps=deps(),
        secrets=Secrets(),
    )
    # 실제 분석가가 받는 문서에는 긴 속보와 여러 거시 항목이 함께 들어온다.
    data["news_macro"]["news"] = {
        "data": {
            "stock": [{"title": "긴 속보", "summary": "발췌 " * 500}] * 40,
            "macro": [{"title": "거시" * 300}] * 20,
        }
    }
    data["news_macro"]["macro"] = {
        f"series_{i}": {"data": {"value": i}, "source": "원천"} for i in range(30)
    }
    evidence = data["news_macro"]["news_evidence"][0]
    reduced = compact_context(data)
    assert len(json.dumps(reduced, ensure_ascii=False).encode()) <= 8000
    row = reduced["news_evidence"][0]
    assert row["source_id"] == evidence["source_id"] and row["risk"] == evidence["risk"]
    assert row["summary"] == evidence["summary"]
    assert shrink(reduced, 24000)["news_evidence"] == reduced["news_evidence"]


def test_canonical_korean_symbol_requires_source_market_for_domestic_matching():
    from trader.kernel.ledger.names import matches_finding, tickers_by_market

    row = {"market": "KR", "tickers": ["0256C0", "GOOG", "ABCDEF"]}
    assert matches_finding(row, "KR", "0256C0", None)
    assert not matches_finding(row, "US", "0256C0", None)
    assert tickers_by_market(row) == {"KR": ["0256C0"], "US": ["ABCDEF", "GOOG"]}
    assert not matches_finding({"tickers": ["0256C0"]}, "KR", "0256C0", None)
