"""판단 시점까지 전문 분석을 마친 뉴스의 인용 근거를 세션별로 선택한다."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from trader.features.ingest import news_analysis_store
from trader.features.ingest.settings import NewsCfg
from trader.kernel.ledger.names import matches_finding, official_name_pattern, tickers_by_market

logger = logging.getLogger("trader.ingest")
_ARTICLES = 4


def news_evidence(
    cfg: NewsCfg,
    *,
    market: str,
    asof: datetime,
    ticker: str | None = None,
    ticker_name: str | None = None,
    urls: set[str] | None = None,
    gaps: list[str] | None = None,
) -> list[dict]:
    """최신 네 기사의 사실·영향·반대 근거를 한 건씩 고른다. 원문은 입력에 복제하지 않는다."""
    gate = cfg.fulltext_from
    if gate is None or asof < gate or (urls is not None and not urls):
        return []
    from trader.features.ingest.fulltext import analysis_root

    try:
        articles = news_analysis_store.analyzed_news(
            analysis_root(),
            since=gate,
            asof=asof,
            received_since=asof - timedelta(hours=cfg.store_hours),
            market=market,
            ticker=ticker,
            ticker_name=ticker_name,
            urls=urls,
            limit=_ARTICLES * 4,
        )
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("기사 전문 근거 조회 실패: %s", type(exc).__name__)
        if gaps is not None:
            gaps.append("news_evidence: 기사 전문 분석 결과를 읽을 수 없음")
        return []
    name = official_name_pattern(ticker, market, ticker_name)
    rows = []
    for article in articles:
        by_market = tickers_by_market(article)
        sole = sum(map(len, by_market.values())) == 1 and matches_finding(
            article, market, ticker, None
        )
        named_title = not article["tickers"] and name and name.search(article["title"])
        selected = {}
        for finding in article["findings"]:
            kind = finding["kind"]
            if kind in selected:
                continue
            scoped_finding = {**finding, "market": article["market"]}
            if finding["tickers"] or not ticker:
                relevant = matches_finding(scoped_finding, market, ticker, None)
            else:
                relevant = (
                    sole
                    or named_title
                    or (name and name.search(" ".join([finding["text"], *finding["evidence"]])))
                )
            if relevant:
                selected[kind] = {
                    "text": finding["text"],
                    "evidence": finding["evidence"],
                    "tickers": tickers_by_market(scoped_finding).get(market, []),
                }
        if not selected:
            continue
        rows.append(
            {
                "source_id": f"news.fulltext.{article['sha256']}",
                "source": article["publisher"] or article["source"],
                "url": article["url"],
                "title": article["title"],
                "published_at": article["published_at"],
                "received_at": article["received_at"],
                "tickers": by_market.get(market, []),
                **selected,
            }
        )
        if len(rows) == _ARTICLES:
            break
    return rows
