"""현물 보유 종목의 중요 공시와 현재판 기사의 전문 분석 실패를 점검한다."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from trader.features.ingest.disclosures import critical_recent
from trader.features.ingest.fulltext import analysis_root
from trader.features.ingest.news_analysis_store import news_analysis_status
from trader.features.ingest.settings import load_sources
from trader.kernel.config import ConfigError
from trader.kernel.execution.ledger import latest_positions
from trader.kernel.ops.types import Item, OpsContext
from trader.kernel.registry.types import HealthArea

DISCLOSURE_DAYS = 3


def check(ctx: OpsContext) -> list[Item]:
    port = ctx.ports.get("accounts")
    accounts = port.accounts() if port is not None else []
    accounts = [a for a in accounts if getattr(a, "asset", "stock") == "stock"]
    out: list[Item] = []
    for market in ctx.settings.markets:
        held: set[str] = set()
        for a in accounts:
            if market not in a.markets:
                continue
            snap = latest_positions(ctx.conn, a.id, market)
            held |= {p["ticker"] for p in (snap or {}).get("positions") or [] if p["qty"]}
        if not held:
            continue
        since = ctx.now - timedelta(days=DISCLOSURE_DAYS)
        rows = critical_recent(ctx.conn, market, since=since, tickers=held)
        if rows:
            out.append(
                Item(
                    f"ingest.disclosure.{market}",
                    "critical",
                    f"{market} 보유 종목 중요 공시 {len(rows)}건 — {rows[-1]['title']}",
                    link="/data#news",
                    count=len(rows),
                )
            )
    article_status = _fulltext_issue()
    if article_status:
        out.append(article_status)
    return out


def _fulltext_issue() -> Item | None:
    try:
        news = load_sources().news
        if not news.enabled or news.fulltext_from is None:
            return None
        counts = news_analysis_status(analysis_root(), since=news.fulltext_from)
    except (ConfigError, OSError, sqlite3.Error, ValueError) as exc:
        return Item(
            "ingest.fulltext_status", "warning", f"기사 분석 상태 조회 실패 ({type(exc).__name__})",
            link="/data#news",
        )
    if not counts["failed"]:
        return None
    scheduled = counts["analysis_retry_scheduled"]
    stopped = counts["analysis_no_retry"]
    return Item(
        "ingest.fulltext_failed", "warning" if stopped else "watch",
        f"현재 전문 분석 실패 기사 {counts['failed']}건 · 자동 재시도 예정 {scheduled}건 · "
        f"자동 재시도 없음 {stopped}건",
        link="/data#news", count=counts["failed"],
    )


AREA = HealthArea("ingest", check)
