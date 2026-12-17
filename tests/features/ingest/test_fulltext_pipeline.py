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


@pytest.mark.parametrize("outcome", ["unchanged", "stale", "acquired"])
def test_refetch_uses_resolved_publisher_once_for_all_markets(conn, monkeypatch, outcome):
    from trader.features.ingest import fulltext
    from trader.features.ingest.fulltext_web import PublicBody

    url = "https://press.example/story"
    candidate = {
        "id": "id",
        "title": "합성 기사",
        "source": "google_rss",
        "url": url,
        "markets": ["KR", "US"],
        "rejected_sha256": "prior-edition",
        "alternate_url": "https://news.google.com/rss/articles/original",
    }
    monkeypatch.setattr(fulltext.store, "waiting_news", lambda *a, **kw: [candidate])
    calls = []
    monkeypatch.setattr(
        fulltext.fulltext_web,
        "fetch_body",
        lambda u, **kw: calls.append(u) or PublicBody("바른 기사 본문", u),
    )
    seen = []

    def observe(root, *, since, items):
        seen.extend(items)
        return {
            "revisions": int(outcome == "acquired"),
            "unchanged": int(outcome == "unchanged"),
            "stale": int(outcome == "stale"),
        }

    monkeypatch.setattr(fulltext.store, "observe_news", observe)
    assert fulltext.fetch_waiting(conn, since=NOW, now=NOW) == {outcome: 1}
    assert calls == [url] and len(seen) == 1
    assert seen[0]["markets"] == ["KR", "US"] and seen[0]["rejected_sha256"] == "prior-edition"


def test_refetch_rejects_only_the_still_current_edition(conn, monkeypatch):
    from trader.features.ingest import fulltext
    from trader.features.ingest.fulltext_web import BodyUnavailable

    candidate = {
        "id": "id",
        "source": "naver",
        "url": "https://press.example/story",
        "alternate_url": "https://portal.example/story",
        "rejected_sha256": "prior-edition",
    }
    monkeypatch.setattr(fulltext.store, "waiting_news", lambda *a, **kw: [candidate])
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        raise BodyUnavailable("access_denied")

    monkeypatch.setattr(fulltext.fulltext_web, "fetch_body", fetch)
    seen = []
    monkeypatch.setattr(fulltext.store, "defer_body", lambda root, **kw: seen.append(kw))
    assert fulltext.fetch_waiting(conn, since=NOW, now=NOW) == {"access_denied": 1}
    assert calls == [candidate["url"]]
    assert seen[0]["rejected_sha256"] == "prior-edition" and seen[0]["retry_at"] is None


def test_public_article_showing_only_its_title_is_checked_again(conn, monkeypatch):
    from datetime import timedelta

    from trader.features.ingest import fulltext
    from trader.features.ingest.fulltext_web import BodyUnavailable

    item = {"id": "story", "source": "naver", "url": "https://press.example/story"}
    monkeypatch.setattr(fulltext.store, "waiting_news", lambda *args, **kw: [item])

    def only_title(*args, **kwargs):
        raise BodyUnavailable("headline_only")

    monkeypatch.setattr(fulltext.fulltext_web, "fetch_body", only_title)
    seen = []
    monkeypatch.setattr(fulltext.store, "defer_body", lambda root, **kw: seen.append(kw))
    assert fulltext.fetch_waiting(conn, since=NOW, now=NOW) == {"headline_only": 1}
    assert seen[0]["retry_at"] == NOW + timedelta(hours=12)


def test_oversized_saveticker_revision_waits_for_a_complete_replacement(
    conn, tmp_path, monkeypatch
):
    from trader.features.ingest import fulltext
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "articles"
    monkeypatch.setattr(fulltext, "analysis_root", lambda: root)
    monkeypatch.setattr(fulltext, "tickers_by_market", lambda item: {"KR": []})
    rows = []
    monkeypatch.setattr(fulltext, "article_revisions", lambda *args, **kw: rows)
    for seq, status, content in [
        (1, "ok", "최초 본문"),
        (2, "body_too_large", ""),
        (3, "ok", "새로 확인한 마지막 문장"),
    ]:
        stamp = NOW + timedelta(seconds=seq)
        rows[:] = [
            dict(
                seq=seq,
                id="s1",
                title="합성 기사",
                body=content,
                detail_status=status,
                first_received_at=NOW,
                received_at=stamp,
            )
        ]
        fulltext.sync_news(conn, since=NOW, now=stamp, capture_root=tmp_path)
        counts = store.news_analysis_status(root, since=NOW)
        if seq == 2:
            assert counts["body_reasons"] == {"body_too_large": 1}
            assert counts["body_no_retry"] == 1 and counts["pending"] == 0
        else:
            assert counts["pending"] == 1 and counts["waiting_body"] == 0


@pytest.mark.parametrize("legacy_cursor", [False, True])
def test_sync_after_prune_or_a_stale_legacy_cursor_keeps_new_articles(
    tmp_path, conn, monkeypatch, legacy_cursor
):
    from tests.features.saveticker.test_store import capture
    from trader.features.ingest import fulltext
    from trader.features.saveticker.store import Store
    from trader.kernel.ledger import control

    data = tmp_path / "data"
    analysis = tmp_path / "articles"
    monkeypatch.setattr(fulltext, "analysis_root", lambda: analysis)
    first = NOW - timedelta(days=3)
    store = Store(data)
    item = {"title": "시험 제목", "kind": "news", "body": "합성 전문", "detail_status": "ok"}
    store.save(capture([dict(item, id="old")], when=first))
    assert fulltext.sync_news(conn, since=first, now=NOW, capture_root=tmp_path)["capture"] == 1
    key = "ingest.fulltext_cursor"
    saved = control.get_flag(conn, key)
    assert store.prune(today=NOW.date(), keep_days=1)["revisions"] == 1
    if legacy_cursor:
        # 구버전이 순번 1까지 정리하고 같은 경로에서 수집 파일을 다시 만든 상황.
        control.set_flag(conn, key, {**saved, "version": 1, "capture": 99})
    Store(data).save(capture([dict(item, id="new")], when=NOW))
    assert fulltext.sync_news(conn, since=first, now=NOW, capture_root=tmp_path)["capture"] == 1
    assert fulltext.sync_news(conn, since=first, now=NOW, capture_root=tmp_path)["capture"] == 0
    assert fulltext.store.news_analysis_status(analysis, since=first)["pending"] == 2
    assert control.get_flag(conn, key)["capture"] > saved["capture"]
