"""SAVE 리포트의 페이지 근거가 실제 분석 도구 응답까지 전달되는 계약."""

import hashlib
import json
from datetime import timedelta

import httpx
import pytest

from tests.features.ingest.helpers import T0
from tests.features.ingest.test_inputs import cfg, deps
from tests.features.saveticker.test_report_store import _attachment, _record
from tests.features.scan.conftest import conn as conn
from tests.features.scan.conftest import lane
from tests.features.scan.conftest import settings as settings
from trader.features.ingest import inputs
from trader.features.ingest.api import Universe
from trader.features.regime import market_view
from trader.features.regime import tools as market_tools
from trader.features.saveticker import reader, report_store
from trader.features.saveticker.settings import SaveTickerCfg
from trader.features.scan import discovery
from trader.features.scan import tools as scan_tools
from trader.features.spot import tools as spot_tools
from trader.kernel.config import Secrets
from trader.kernel.session import tooling


@pytest.fixture
def report_root(project, monkeypatch):
    root = project / "state" / "external" / "saveticker"
    latest = {
        "report_date": "2026-10-09",
        "page_count": 31,
        "findings": [
            {"kind": "outlook", "pages": [3], "text": "합성 시장 전망", "tickers": []},
            {"kind": "sector", "pages": [11], "text": "합성 산업 전망", "tickers": []},
            {"kind": "risk", "pages": [27, 30], "text": "합성 수요 둔화", "tickers": []},
            {"kind": "ticker", "pages": [29], "text": "국내 기업 근거", "tickers": ["000001.KR"]},
            {"kind": "ticker", "pages": [31], "text": "해외 기업 근거", "tickers": ["TEST"]},
        ],
    }
    old = {
        "report_date": "2026-10-02",
        "page_count": 19,
        "findings": [
            {"kind": "ticker", "pages": [13], "text": "시험사 발주 증가", "tickers": ["005930.KR"]},
            {"kind": "risk", "pages": [18, 19], "text": "시험사 발주 취소", "tickers": ["005930"]},
            {"kind": "metric", "pages": [16], "text": "무관한 수치", "tickers": ["TEST"]},
        ],
    }

    # 과거 세션이 실제로 읽을 수 있던 시점을 만든다. PDF 판독기만 합성 결과를 반환한다.
    monkeypatch.setattr(report_store, "now_iso", lambda **kw: T0.isoformat(timespec="microseconds"))
    analyses = {}
    for document in (old, latest):
        source = f"%PDF-{document['report_date']}".encode()
        pdf = _attachment(root, source)
        _record(root, document["report_date"], T0 - timedelta(minutes=1), pdf)
        analyses[source] = {"page_count": document["page_count"], "findings": document["findings"]}

    def analyze(path):
        return analyses[path.read_bytes()]

    for _ in analyses:
        assert report_store.process_one(root, analyze)["status"] == "done"
    return root


def test_market_and_discovery_tools_deliver_latest_pdf_page_evidence(
    report_root, project, conn, settings
):
    state = project / "state"
    mctx = market_tools.MarketToolContext(settings, conn, state=state)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503))) as http:
        raw = market_view.build_inputs(
            lane(conn, settings, now=T0), market="KR", today=T0.date(), asof=T0, http=http
        )
    market_view.save_inputs(raw, market="KR", today=T0.date(), state=state)
    market = market_tools.market_bundle(mctx, market="KR", date=T0.date(), kind="analyst")["data"]
    discovery.build_inputs(
        conn,
        settings,
        Universe(kr=["000001"]),
        market="KR",
        today=T0.date(),
        asof=T0,
        quant_candidates=[],
        now=lambda: T0,
        state=state,
    )
    scan = scan_tools.discovery_inputs(
        scan_tools.ScanToolContext(settings, conn, state=state), market="KR", date=T0.date()
    )["data"]
    for context in [market, scan]:
        by_kind = context["saveticker"].get("report_evidence") or {}
        assert set(by_kind) == {"outlook", "sector", "risk", "ticker"}
        risk = by_kind["risk"][0]
        assert (risk["text"], risk["pages"], risk["report_date"]) == (
            "합성 수요 둔화",
            [27, 30],
            "2026-10-09",
        )
        assert hashlib.sha256(b"%PDF-2026-10-09").hexdigest() in risk["source_id"]
        assert [row["text"] for row in by_kind["ticker"]] == ["국내 기업 근거"]


def test_ticker_analyst_gets_only_matching_report_findings_and_receipt(report_root, project):
    state = project / "state"
    inputs.collect_and_save(
        ticker="005930",
        market="KR",
        exchange=None,
        asof=T0,
        cfg=cfg(),
        deps=deps(),
        secrets=Secrets(),
        state=state,
        saveticker_cfg=SaveTickerCfg(dir=str(report_root)),
    )
    role = spot_tools.checkpoint_read(
        spot_tools.ToolContext(settings=None, accounts=[], state=state, now=lambda: T0),
        ticker="005930",
        market="KR",
        date=T0.date(),
        stage="00_inputs",
        section="sentiment",
    )["data"]
    by_kind = role["saveticker"]["data"].get("report_evidence") or {}
    assert set(by_kind) == {"ticker", "risk"}
    assert by_kind["ticker"][0]["text"] == "시험사 발주 증가"
    opposing = by_kind["risk"][0]
    assert opposing["pages"] == [18, 19] and opposing["text"] == "시험사 발주 취소"
    assert opposing["report_date"] == "2026-10-02"
    assert hashlib.sha256(b"%PDF-2026-10-02").hexdigest() in opposing["source_id"]
    receipts = list(state.glob("runs/**/input_receipts/*.json"))
    assert any(opposing["source_id"] in f.read_text(encoding="utf-8") for f in receipts)
    assert not any(opposing["text"] in f.read_text(encoding="utf-8") for f in receipts)


def test_legacy_snapshot_cannot_relabel_report_symbol_across_markets(report_root):
    snap = reader.snapshot(report_root, asof=T0)
    assert reader.for_ticker(snap, "test", market="US")["report_evidence"]["ticker"][0]["text"] == (
        "해외 기업 근거"
    )
    assert not reader.for_ticker(snap, "TEST", market="KR")["report_evidence"]


def test_report_page_identity_survives_context_compaction(report_root):
    snap = reader.snapshot(report_root, asof=T0, market="KR")
    by_kind = snap.get("report_evidence") or {}
    assert by_kind.get("risk")
    # 다른 원천의 긴 문자열 때문에 목록과 텍스트 축약이 모두 일어나게 한다.
    context = {"saveticker": snap, "news": [{"title": "가" * 1800}] * 30}
    reduced = tooling.compact_context(context)
    assert len(json.dumps(reduced, ensure_ascii=False).encode()) <= 8000
    risk = reduced["saveticker"]["report_evidence"]["risk"][0]
    assert risk["source_id"] == by_kind["risk"][0]["source_id"] and risk["pages"] == [27, 30]
    assert risk["text"] == "합성 수요 둔화"


def test_large_report_includes_later_pages_with_a_bounded_prompt(report_root, monkeypatch):
    docs = [
        {
            "report_date": "2026-10-09",
            "sha256": "d" * 64,
            "page_count": 90,
            "findings": [
                {"kind": "metric", "pages": [p], "text": f"합성 지표 {p}", "tickers": []}
                for p in range(1, 91)
            ],
        }
    ]
    monkeypatch.setattr(reader, "research_reports", lambda root, *, asof: docs)
    metrics = reader.snapshot(report_root, market="KR", asof=T0)["report_evidence"]["metric"]
    assert len(metrics) <= 3
    assert metrics[0]["pages"] == [1] and metrics[-1]["pages"] == [90]


def test_unreadable_analysis_store_preserves_legacy_snapshot(tmp_path):
    import shutil

    from tests.features.saveticker.test_reader import SAMPLE, T_AFTER

    root = tmp_path / "collector"
    shutil.copytree(SAMPLE, root)
    (root / "data" / "report-analysis.sqlite3").write_bytes(b"not-a-database")
    result = reader.snapshot(root, asof=T_AFTER, market="US")
    assert result["report"]["excerpt"] and result["movers"]["gain"]
    assert not result["report_evidence"]
    assert any("report" in gap for gap in result["data_gaps"])


def test_ticker_input_uses_official_korean_name_when_code_is_absent(report_root, monkeypatch):
    # DART가 005930에 대해 반환하는 공식명을 실제 종목 수집 경로로 전달한다.
    findings = [
        {"kind": "ticker", "text": title, "pages": [i + 1], "tickers": tickers}
        for i, (title, tickers) in enumerate(
            [
                ("삼성전자는 합성 설비 수율을 공개했다.", []),
                ("삼성전자우는 합성 배당 표에 포함됐다.", []),
                ("가상삼성전자는 별개 법인이다.", []),
                ("삼성은 그룹 차원의 합성 목표를 발표했다.", []),
                ("삼성전자는 비교표에만 등장했다.", ["000001.KR"]),
            ]
        )
    ]
    monkeypatch.setattr(
        reader,
        "research_reports",
        lambda root, *, asof: [
            {"report_date": "2026-10-02", "sha256": "a" * 64, "page_count": 5, "findings": findings}
        ],
    )
    built = inputs.build_inputs(
        ticker="005930",
        market="KR",
        exchange=None,
        asof=T0,
        cfg=cfg(),
        deps=deps(),
        secrets=Secrets(),
        saveticker_cfg=SaveTickerCfg(dir=str(report_root)),
    )
    assert built["meta"]["name"] == "삼성전자"
    matches = built["sentiment"]["saveticker"]["data"]["report_evidence"].get("ticker", [])
    assert [(r["text"], r["pages"]) for r in matches] == [
        ("삼성전자는 합성 설비 수율을 공개했다.", [1])
    ]
    assert matches[0]["tickers"] == [] and matches[0]["matched_name"] == "삼성전자"


def test_english_official_name_excludes_fragments_and_ticker_fallback(report_root, monkeypatch):
    findings = [
        {"kind": "ticker", "pages": [i], "tickers": [], "text": text}
        for i, text in enumerate(
            [
                "Bright Lake Inc. lowered guidance.",
                "Bright Lakehouse revised costs.",
                "Bright Lake revised costs.",
                "TEST announced an event.",
                "A rose.",
            ],
            1,
        )
    ]
    monkeypatch.setattr(
        reader,
        "research_reports",
        lambda root, *, asof: [
            {"report_date": "2026-10-08", "sha256": "a" * 64, "page_count": 5, "findings": findings}
        ],
    )

    def matched(ticker, name):
        snap = reader.snapshot(report_root, market="US", ticker=ticker, ticker_name=name, asof=T0)
        return snap["report_evidence"].get("ticker", [])

    assert [r["pages"] for r in matched("TEST", "BRIGHT LAKE INC.")] == [[1]]
    assert not matched("TEST", "TEST")
    assert not matched("TEST", "A")


def test_market_looks_past_newer_other_market_only_report(report_root, monkeypatch):
    original = reader.research_reports(report_root, asof=T0)
    foreign = {
        **original[0],
        "report_date": "2026-10-10",
        "sha256": "f" * 64,
        "findings": [
            {"kind": "ticker", "pages": [1], "text": "미국 단독 근거", "tickers": ["USX"]}
        ],
    }
    monkeypatch.setattr(reader, "research_reports", lambda root, *, asof: [foreign, *original])
    for market, expected in (("KR", "2026-10-09"), ("US", "2026-10-10")):
        groups = reader.snapshot(report_root, market=market, asof=T0)["report_evidence"]
        assert {r["report_date"] for rows in groups.values() for r in rows} == {expected}
