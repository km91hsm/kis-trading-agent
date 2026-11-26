from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from trader.features.ingest.settings import NewsCfg

NOW = datetime(2026, 11, 26, 6, tzinfo=UTC)


def test_cutover_requires_timezone_and_preserves_custom_start():
    assert NewsCfg().fulltext_from is None
    assert NewsCfg(fulltext_from=NOW).fulltext_from == NOW
    with pytest.raises(ValidationError):
        NewsCfg(fulltext_from="2026-11-26T15:00:00")


def test_market_adapter_submits_complete_body_leaves_descriptions_pending(conn, monkeypatch):
    from trader.features.ingest import fulltext, news_analysis_store, news_store

    rows = []
    monkeypatch.setattr(
        news_analysis_store, "observe_news", lambda root, *, since, items: rows.extend(items)
    )
    old = NOW - timedelta(hours=1)
    item = {
        "title": "합성 기사",
        "url": "https://example.org/news/a",
        "source": "테스트 발행처",
        "origin": "google_rss",
        "summary": "짧은 검색 설명",
        "received_at": NOW.isoformat(),
    }
    news_store.insert_items(
        conn,
        [{**item, "received_at": old.isoformat()}],
        market="KR",
        source="google_rss",
        query="시장",
        lang="ko",
        names={},
    )
    fulltext.observe_collected(
        [item, {**item, "url": "https://example.org/news/b", "body": "첫 문단\n마지막 문단"}],
        since=NOW,
        asof=NOW,
        market="KR",
        conn=conn,
    )
    assert rows[0]["first_received_at"] == old.isoformat()
    assert not rows[0].get("body")
    assert rows[1]["body"].endswith("마지막 문단")
    assert rows[0]["source"] == "google_rss"


def test_saveticker_revisions_keep_first_seen_and_full_body_on_late_delivery(tmp_path):
    import json
    import sqlite3

    from trader.features.saveticker.api import article_revisions
    from trader.features.saveticker.store import Store

    root = tmp_path / "feed"
    Store(root / "data")
    item = {"id": "s1", "kind": "news", "title": "합성", "body": "", "publisher": "합성"}
    with sqlite3.connect(root / "data/feed.sqlite3") as db:
        for n, stamp in enumerate([NOW - timedelta(hours=1), NOW], start=1):
            value = {**item, "body": "" if n == 1 else "본문의 끝"}
            db.execute(
                "insert into revisions(stream,item_id,received_at,digest,payload) "
                "values('news_all',?,?,?,?)",
                ("s1", stamp.isoformat(), str(n), json.dumps(value)),
            )
    rows = article_revisions(root, since=NOW, asof=NOW, after=0)
    assert len(rows) == 1 and rows[0]["body"].endswith("끝")
    assert rows[0]["first_received_at"] == (NOW - timedelta(hours=1)).isoformat()
    assert not article_revisions(root, since=NOW, asof=NOW, after=rows[0]["seq"])


def test_publisher_rate_limit_keeps_other_aggregator_articles_available(
    conn, tmp_path, monkeypatch
):
    from trader.features.ingest import fulltext, fulltext_web
    from trader.features.ingest import news_analysis_store as store
    from trader.kernel.ledger import control

    monkeypatch.setattr(fulltext, "analysis_root", lambda: tmp_path)
    urls = ["https://news.google.com/a", "https://news.google.com/b"]
    store.observe_news(
        tmp_path,
        since=NOW,
        items=[
            {
                "id": url,
                "url": url,
                "title": url[-1],
                "source": "google_rss",
                "market": "US",
                "received_at": NOW,
            }
            for url in urls
        ],
    )

    def obtain(url, *, check_host=None):
        if check_host:
            check_host("news.google.com")
        if url == urls[0]:
            failure = fulltext_web.BodyUnavailable("rate_limited", retry_s=3600)
            failure.host = "limited.example.org"
            raise failure
        return fulltext_web.PublicBody("합성 발행처의 본문 끝", "https://allowed.example.org/b")

    monkeypatch.setattr(fulltext_web, "fetch_body", obtain)
    values = fulltext.fetch_waiting(conn, since=NOW, now=NOW)
    assert values == {"rate_limited": 1, "acquired": 1}
    assert set(control.get_flag(conn, "ingest.fulltext_origin_retry")) == {"limited.example.org"}


def test_google_publisher_link_survives_plain_ledger_reobservation(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    base = {
        "id": "g",
        "title": "합성 발행처 - 뉴스",
        "received_at": NOW,
        "market": "US",
        "source": "google_rss",
        "url": "https://news.google.com/rss/articles/g",
    }
    store.observe_news(
        tmp_path,
        since=NOW,
        items=[{**base, "publisher": "뉴스", "publisher_url": "https://publisher.example/"}],
    )
    store.observe_news(tmp_path, since=NOW, items=[{**base, "publisher": "google_rss"}])
    (row,) = store.waiting_news(tmp_path, since=NOW, asof=NOW)
    assert row["publisher_url"] == "https://publisher.example/"
    assert row["publisher"] == "뉴스"
