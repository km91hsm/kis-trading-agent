"""시장·종목 뉴스 수집에서 기사 전용 저장소로 넘기고 본문을 확보한 순서대로 분석한다."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import urlsplit

from trader.features.ingest import fulltext_web
from trader.features.ingest import news_analysis_store as store
from trader.features.ingest.news_store import url_hash
from trader.features.ingest.settings import load_sources
from trader.features.saveticker.api import (
    article_revisions,
    load_cfg,
    resolve_dir,
    tickers_by_market,
)
from trader.kernel.ledger import control
from trader.kernel.platform.paths import state_dir
from trader.kernel.registry.types import JobSpec


def analysis_root():
    return state_dir() / "news-fulltext"


def observe_collected(items, *, market, since, asof, conn):
    """검색 결과에는 실제 제공된 본문만 전달한다. 저장소의 최초 수신을 기준으로 소급을 막는다."""
    if not items or since is None:
        return
    observed = []
    for item in items:
        url = str(item.get("url") or "").strip()
        if not url or not item.get("title"):
            continue
        first = conn.execute(
            "SELECT MIN(received_at) FROM news_items WHERE url_hash IN (?,?)",
            (url_hash(url, "KR"), url_hash(url, "US")),
        ).fetchone()[0]
        stamp = item.get("received_at") or asof.isoformat()
        observed.append(
            {
                **item,
                "id": url,
                "url": url,
                "source": item.get("origin") or item.get("source"),
                "publisher": item.get("publisher") or item.get("source"),
                "market": market,
                "first_received_at": first or stamp,
                "received_at": stamp,
                "body": item.get("body") or "",
            }
        )
    store.observe_news(analysis_root(), since=since, items=observed)


def sync_news(conn, *, since, now, capture_root):
    """원장에 들어온 시장 기사와 세이브티커 본문 개정을 중단 지점부터 복구한다."""
    key = "ingest.fulltext_cursor"
    saved = control.get_flag(conn, key) or {}
    if saved.get("version") not in (1, 2) or saved.get("since") != since.isoformat():
        saved = {}
    start = int(saved.get("ledger") or 0)
    rows = conn.execute(
        "SELECT id,market,source,title,url,published_at,received_at,tickers_json "
        "FROM news_items WHERE id>? AND received_at BETWEEN ? AND ? "
        "AND source NOT LIKE 'saveticker:%' AND COALESCE(query,'') NOT IN "
        "('disclosure','news_reports') ORDER BY id LIMIT 2000",
        (start, since.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()),
    ).fetchall()
    if rows:
        markets = {}
        for row in rows:
            item = dict(row)
            item["tickers"] = json.loads(item.pop("tickers_json") or "[]")
            markets.setdefault(item.pop("market"), []).append(item)
        for market, articles in markets.items():
            observe_collected(articles, market=market, since=since, asof=now, conn=conn)
        start = rows[-1]["id"]
    # v1 수집기는 정리한 개정 번호를 재사용했다. 원장 진행도는 유지하고 보관 중인
    # 수집분만 동의 시점부터 한 번 재확인한다. 동일 판본의 분석은 재실행하지 않는다.
    resume = saved.get("version") == 2 and str(capture_root) == saved.get("root")
    after = int(saved.get("capture") or 0) if resume else 0
    raw = (
        article_revisions(capture_root, since=since, asof=now, after=after) if capture_root else []
    )
    items = []
    for item in raw:
        for market, tickers in tickers_by_market(item).items():
            url = item.get("source_url") or f"https://www.saveticker.com/news#{item['id']}"
            items.append(
                {
                    **item,
                    "id": url,
                    "url": item.get("source_url"),
                    "source": "saveticker",
                    "market": market,
                    "tickers": [
                        t + ".KR" if market == "KR" and not t.isdigit() else t for t in tickers
                    ],
                    "body": item.get("body") or "",
                    "body_reason": "body_too_large"
                    if item.get("detail_status") == "body_too_large"
                    else None,
                }
            )
    if items:
        store.observe_news(analysis_root(), since=since, items=items)
        for item in items:
            if item.get("detail_status") == "ok" and not item["body"].strip() and not item["url"]:
                store.defer_body(
                    analysis_root(),
                    item_id=item["id"],
                    reason="headline_only",
                    retry_at=None,
                    checked_at=now,
                )
    control.set_flag(
        conn,
        key,
        {
            "version": 2,
            "since": since.isoformat(),
            "ledger": start,
            "root": str(capture_root),
            "capture": raw[-1]["seq"] if raw else after,
        },
    )
    return {"ledger": len(rows), "capture": len(raw)}


def fetch_waiting(conn, *, since, now, cancel=None):
    root = analysis_root()
    key = "ingest.fulltext_origin_retry"
    cooldown = {
        k: v
        for k, v in (control.get_flag(conn, key) or {}).items()
        if datetime.fromisoformat(v) > now
    }

    def check_host(host):
        if host in cooldown:
            delay = (datetime.fromisoformat(cooldown[host]) - now).total_seconds()
            raise fulltext_web.BodyUnavailable("rate_limited", retry_s=max(1, int(delay)))

    counts = Counter()
    for item in store.waiting_news(root, since=since, asof=now, limit=40):
        if cancel is not None and cancel.is_set():
            break
        urls = list(dict.fromkeys(u for u in [item.get("url"), item.get("alternate_url")] if u))
        google = item.get("source") == "google_rss"
        if google and item.get("alternate_url"):
            # 판본 재수집에서는 해결된 발행처 URL이 앞에, 최초 RSS 링크가 뒤에 올 수 있다.
            direct = [u for u in urls if urlsplit(u).hostname != "news.google.com"]
            urls = direct or urls[:1]
        for url in urls:
            try:
                if google and item.get("publisher_url") and not item.get("alternate_url"):
                    from trader.features.ingest.publisher_links import publisher_article

                    url = (
                        publisher_article(
                            item["publisher_url"],
                            item["title"],
                            item["publisher"],
                            check_host=check_host,
                        )
                        or url
                    )
                body = fulltext_web.fetch_body(url, check_host=check_host)
            except (ValueError, OSError) as exc:
                reason = getattr(exc, "reason", "unsafe_url")
                delay = getattr(exc, "retry_s", None)
                retry_at = now + timedelta(seconds=min(delay, 31_536_000)) if delay else None
                host = getattr(exc, "host", None)
                if reason == "rate_limited" and retry_at and host:
                    cooldown[host] = retry_at.isoformat()
                if (
                    reason in {"network_error", "timeout", "http_error", "rate_limited"}
                    and not retry_at
                ):
                    retry_at = now + timedelta(hours=1)
                if reason in {
                    "aggregator_link",
                    "body_unavailable",
                    "partial_body",
                    "headline_only",
                    "unreadable_body",
                }:
                    retry_at = now + timedelta(hours=12)
                if (
                    len(urls) > 1
                    and url != urls[-1]
                    and reason
                    in {
                        "aggregator_link",
                        "body_unavailable",
                        "not_found",
                        "unsupported_type",
                    }
                ):
                    continue
                store.defer_body(
                    root,
                    item_id=item["id"],
                    reason=reason,
                    retry_at=retry_at,
                    checked_at=now,
                    rejected_sha256=item.get("rejected_sha256"),
                )
                counts[reason] += 1
                break
            stamp = datetime.now(UTC)
            # 조회 잡 스레드 대기 동안 수신 시각은 지나갈 수 있다.
            received = store.observe_news(
                root,
                since=since,
                items=[
                    {
                        **item,
                        "received_at": stamp,
                        "body": body.text,
                        "url": body.url,
                        "alternate_url": item["url"]
                        if item["url"] != body.url
                        else item.get("alternate_url"),
                    }
                ],
            )
            if received["unchanged"]:
                counts["unchanged"] += 1
            elif received["stale"]:
                counts["stale"] += 1
            else:
                counts["acquired"] += 1
            break
    control.set_flag(conn, key, cooldown)
    return dict(counts)


def process_batch(conn, *, since, settings, cancel=None):
    from trader.features.ingest.news_analysis_model import analyze_news_batch
    from trader.kernel.session import codex

    return store.process_news(
        analysis_root(),
        since=since,
        analyze=partial(
            analyze_news_batch,
            cancel=cancel,
            call_budget=partial(codex.document_call, conn, settings),
        ),
    )


def work(ctx, job):
    cfg = load_sources(registry=ctx.registry).news
    if cfg.fulltext_from is None or not cfg.enabled or ctx.stop_event.is_set():
        return {"skipped": "기사 전문 분석 대기"}
    with closing(ctx.conn_factory()) as conn:
        if job.id == "news_fulltext_analysis":
            out = process_batch(
                conn, since=cfg.fulltext_from, settings=ctx.settings, cancel=ctx.stop_event
            )
            if out.get("status") == "failed":
                out["error"] = "기사 전문 분석 실패"
            return out
        capture = load_cfg(registry=ctx.registry)
        out = sync_news(
            conn,
            since=cfg.fulltext_from,
            now=ctx.now(),
            capture_root=resolve_dir(capture.dir) if capture.collect else None,
        )
        out["articles"] = fetch_waiting(
            conn, since=cfg.fulltext_from, now=ctx.now(), cancel=ctx.stop_event
        )
        return out


JOBS = tuple(
    JobSpec(
        id=kind,
        kind=kind,
        trigger="interval",
        per_market=False,
        schedule_key="news_collect.fulltext_interval_s",
        interval_s=60,
        enabled=None,
        gate="none",
        heavy=False,
        misfire="default",
        catch_up="none",
        start_soon_s=start,
        body=work,
    )
    for kind, start in [("news_fulltext_collect", 15), ("news_fulltext_analysis", 30)]
)
