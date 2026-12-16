from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

SINCE = datetime(2024, 1, 1, tzinfo=UTC)


def article(key, *, body="", stamp=SINCE, first=SINCE, **extra):
    return {
        "id": key,
        "title": f"합성 뉴스 {key}",
        "source": "네이버 합성 매체",
        "url": f"https://news.example/{key}",
        "first_received_at": first,
        "received_at": stamp,
        "body": body,
        "tickers": [],
        "market": "KR",
        **extra,
    }


def analysis(item):
    return {
        "findings": [
            {"kind": "summary", "text": "합성 요약", "evidence": [item["body"][-8:]], "tickers": []}
        ],
        "tickers": [],
    }


def analyze(items):
    return {item["id"]: analysis(item) for item in items}


def test_only_newly_observed_bodies_are_batched_intact_and_pending_does_not_erase_them(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "off"
    assert store.news_analysis_status(root, since=SINCE)["total"] == 0
    assert store.analyzed_news(root, since=SINCE, asof=SINCE) == []
    assert not root.exists()
    prior = SINCE - timedelta(seconds=1)
    body = "전문 합성 문장 " * 200 + "마지막 수치 72%"
    store.observe_news(
        root,
        since=SINCE,
        items=[
            article("old", first=prior, stamp=prior),
            article("next"),
            article("empty"),
        ],
    )
    store.observe_news(
        root,
        since=SINCE,
        items=[
            article("old", body="동의 전에 최초 수집"),
            article("next", body=body),
            article("next", stamp=SINCE + timedelta(days=1)),
            article("second", body="다른 매체의 합성 전문", source="독립 합성사"),
        ],
    )
    state = store.news_analysis_status(root, since=SINCE)
    assert (state["total"], state["waiting_body"], state["pending"]) == (3, 1, 2)
    batches = []

    def model(items):
        batches.append(items)
        return analyze(items)

    processed = store.process_news(root, since=SINCE, analyze=model)
    assert processed["status"] == "done" and processed["count"] == 2
    assert len(batches) == 1 and {x["body"] for x in batches[0]} == {body, "다른 매체의 합성 전문"}
    assert all("url" not in x and len(x["id"]) == 64 for x in batches[0])
    assert store.process_news(root, since=SINCE, analyze=model)["status"] == "idle"
    assert len(store.analyzed_news(root, since=SINCE, asof=datetime.now(UTC))) == 2


def test_changed_body_hides_previous_analysis_until_new_version_finishes(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "news"
    store.observe_news(root, since=SINCE, items=[article("one", body="첫 합성 원문")])
    before = datetime.now(UTC)
    store.process_news(root, since=SINCE, analyze=analyze)
    first_at = datetime.now(UTC)
    assert store.analyzed_news(root, since=SINCE, asof=before) == []
    (first,) = store.analyzed_news(root, since=SINCE, asof=first_at)
    received = datetime.now(UTC)
    changed = article("one", body="수정된 전문", stamp=received)
    store.observe_news(root, since=SINCE, items=[changed, changed])
    assert store.analyzed_news(root, since=SINCE, asof=received) == []
    assert store.analyzed_news(root, since=SINCE, asof=first_at) == [first]
    store.process_news(root, since=SINCE, analyze=analyze)
    (second,) = store.analyzed_news(root, since=SINCE, asof=datetime.now(UTC))
    assert second["sha256"] != first["sha256"] and second["item_id"] == first["item_id"]
    assert second["source"] == "네이버 합성 매체" and "body" not in second


def test_body_fetch_queue_respects_retry_time_and_keeps_native_saveticker_waiting(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "news"
    store.observe_news(
        root,
        since=SINCE,
        items=[
            article("a"),
            article("b", alternate_url="https://other.example/a"),
            article(
                "native", source="saveticker:합성", url="https://www.saveticker.com/news#native"
            ),
        ],
    )
    assert {r["id"] for r in store.waiting_news(root, since=SINCE, asof=SINCE)} == {"a", "b"}
    later = SINCE + timedelta(hours=2)
    store.defer_body(root, item_id="a", checked_at=SINCE, retry_at=later, reason="rate_limited")
    rows = store.waiting_news(root, since=SINCE, asof=SINCE, limit=1)
    assert [r["id"] for r in rows] == ["b"] and rows[0]["alternate_url"]
    assert len(store.waiting_news(root, since=SINCE, asof=later)) == 2
    status = store.news_analysis_status(root, since=SINCE)
    assert status["waiting_body"] == 3 and status["body_reasons"]["rate_limited"] == 1
    store.observe_news(
        root, since=SINCE, items=[article("a", body="나중 획득한 전체 본문", stamp=later)]
    )
    assert store.news_analysis_status(root, since=SINCE)["unavailable"] == 0


def test_partial_success_is_retained_and_global_failure_suppresses_paid_retries(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "news"
    store.observe_news(root, since=SINCE, items=[article(k, body="합성 전문") for k in "ab"])

    class Interrupted(RuntimeError):
        code = "model_quota"
        global_failure = retryable = True

    def partial(items):
        problem = Interrupted("PRIVATE 본문이 섞인 실패")
        problem.partial_results = {items[0]["id"]: analysis(items[0])}
        raise problem

    out = store.process_news(root, since=SINCE, analyze=partial)
    assert out["status"] == "failed" and out["done"] == 1 and "PRIVATE" not in str(out)
    assert store.news_analysis_status(root, since=SINCE)["done"] == 1
    store.observe_news(root, since=SINCE, items=[article("c", body="새 한 건")])
    assert store.process_news(root, since=SINCE, analyze=analyze)["status"] == "idle"


def test_new_observations_can_be_written_while_model_is_running(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    start, finish = Event(), Event()
    root = tmp_path / "news"
    store.observe_news(root, since=SINCE, items=[article("a", body="원본")])

    def slow(items):
        start.set()
        assert finish.wait(5)
        return analyze(items)

    with ThreadPoolExecutor() as pool:
        future = pool.submit(store.process_news, root, since=SINCE, analyze=slow)
        try:
            assert start.wait(3)
            assert store.process_news(root, since=SINCE, analyze=analyze)["status"] == "idle"
            store.observe_news(
                root, since=SINCE, items=[article("a", body="새 원본", stamp=datetime.now(UTC))]
            )
        finally:
            finish.set()
        assert future.result()["status"] == "done"
    assert store.news_analysis_status(root, since=SINCE)["pending"] == 1
    assert store.analyzed_news(root, since=SINCE, asof=datetime.now(UTC)) == []


def test_market_and_symbol_applied_before_limit_without_future_market_tags(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    root = tmp_path / "news"
    store.observe_news(
        root,
        since=SINCE,
        items=[
            article("x", body="합성 종목", tickers=["123456.KR"]),
            article(
                "y",
                body="미국 합성",
                market="US",
                tickers=["TEST"],
                stamp=SINCE + timedelta(seconds=1),
            ),
        ],
    )
    store.process_news(root, since=SINCE, analyze=analyze)
    cutoff = datetime.now(UTC)
    matches = store.analyzed_news(
        root, since=SINCE, asof=cutoff, market="KR", ticker="123456", limit=1
    )
    assert len(matches) == 1 and matches[0]["title"].endswith("x")
    assert matches[0]["markets"] == ["KR"]
    store.observe_news(
        root, since=SINCE, items=[article("x", market="US", stamp=cutoff + timedelta(days=1))]
    )
    assert not store.analyzed_news(root, since=SINCE, asof=cutoff, market="US", ticker="123456")


def test_missing_or_malformed_model_findings_never_mark_an_article_complete(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(tmp_path, since=SINCE, items=[article(k, body="검증할 전문") for k in "ab"])

    def invalid(items):
        return {items[0]["id"]: {"findings": "PRIVATE raw output"}}

    outcome = store.process_news(tmp_path, since=SINCE, analyze=invalid)
    assert outcome["status"] == "failed" and outcome["done"] == 0
    state = store.news_analysis_status(tmp_path, since=SINCE)
    assert state["done"] == 0 and state["failed"] == 2


def test_status_reports_distinct_articles_and_body_coverage_by_origin(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(
        tmp_path,
        since=SINCE,
        items=[
            article("a", source="saveticker:합성매체"),
            article("a", source="saveticker:합성매체", market="US"),
            article("b", source="google_rss", body="기사 전문"),
            article("c", source="naver"),
        ],
    )
    store.process_news(tmp_path, since=SINCE, analyze=analyze)
    status = store.news_analysis_status(tmp_path, since=SINCE)
    origins = status["by_source"]
    assert origins["saveticker"]["total"] == origins["saveticker"]["waiting_body"] == 1
    assert origins["google_rss"]["done"] == 1 and origins["naver"]["waiting_body"] == 1
    assert sum(row["total"] for row in origins.values()) == status["total"] == 3


def test_retrieval_loop_reuses_original_canonical_url_without_duplicate_article(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    canonical = "https://publisher.example/path/001?doc=v1"
    store.observe_news(tmp_path, since=SINCE, items=[article(canonical, url=canonical)])
    (first,) = store.waiting_news(tmp_path, since=SINCE, asof=SINCE)
    assert first["id"] == first["item_id"] == canonical
    retry = SINCE + timedelta(hours=2)
    store.defer_body(
        tmp_path, item_id=first["id"], reason="rate_limited", checked_at=SINCE, retry_at=retry
    )
    assert not store.waiting_news(tmp_path, since=SINCE, asof=SINCE)
    (item,) = store.waiting_news(tmp_path, since=SINCE, asof=retry)
    store.observe_news(
        tmp_path, since=SINCE, items=[{**item, "received_at": retry, "body": "합성 전문"}]
    )
    assert not store.waiting_news(tmp_path, since=SINCE, asof=retry)
    assert store.process_news(tmp_path, since=SINCE, analyze=analyze)["count"] == 1
    status = store.news_analysis_status(tmp_path, since=SINCE)
    assert status["total"] == status["done"] == 1 and status["unavailable"] == 0


def test_recent_window_excludes_stale_publications_before_limit(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    boundary = SINCE + timedelta(days=10)
    for key, published, stamp in [
        ("keep", boundary, boundary),
        ("stale", SINCE, boundary + timedelta(days=1)),
        ("earlier", SINCE, SINCE),
    ]:
        store.observe_news(
            tmp_path,
            since=SINCE,
            items=[article(key, body="합성 전문", stamp=stamp, published_at=published)],
        )
    store.process_news(tmp_path, since=SINCE, analyze=analyze)
    (current,) = store.analyzed_news(
        tmp_path, since=SINCE, asof=datetime.now(UTC), received_since=boundary, limit=1
    )
    assert current["title"].endswith("keep")


def test_requested_news_url_matches_alternative_before_limit_and_empty_set_selects_none(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    alt = "https://media.example/normal"
    store.observe_news(
        tmp_path,
        since=SINCE,
        items=[
            article("target", alternate_url=alt, body="먼저 온 전문"),
            article("other", stamp=SINCE + timedelta(hours=1), body="나중에 온 전문"),
        ],
    )
    store.process_news(tmp_path, since=SINCE, analyze=analyze)
    now = datetime.now(UTC)
    (row,) = store.analyzed_news(tmp_path, since=SINCE, asof=now, urls={alt}, limit=1)
    assert row["title"].endswith("target")
    assert store.analyzed_news(tmp_path, since=SINCE, asof=now, urls=set()) == []


def test_read_analyzed_body_obeys_consent_and_asof(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(tmp_path, since=SINCE, items=[article("article", body="첫 문단\n끝에 정정")])
    store.process_news(tmp_path, since=SINCE, analyze=analyze)
    now = datetime.now(UTC)
    row = store.analyzed_news(tmp_path, since=SINCE, asof=now)[0]
    assert (
        store.analyzed_body(tmp_path, since=SINCE, asof=now, sha256=row["sha256"])
        == "첫 문단\n끝에 정정"
    )
    assert store.analyzed_body(tmp_path, since=SINCE, asof=SINCE, sha256=row["sha256"]) is None
    assert store.analyzed_body(tmp_path, since=now, asof=now, sha256=row["sha256"]) is None


def test_repeated_local_failures_are_retried_alone_then_held_until_the_body_changes(
    tmp_path, monkeypatch
):
    from trader.features.ingest import news_analysis_store as store
    from trader.features.ingest.news_analysis_model import NewsAnalysisError

    now = SINCE + timedelta(hours=1)
    monkeypatch.setattr(store, "now_iso", lambda **kw: now.isoformat(timespec="microseconds"))
    store.observe_news(tmp_path, since=SINCE, items=[article(k, body="합성 본문") for k in "ab"])
    batches = []

    def timeout(items):
        batches.append(items)
        raise NewsAnalysisError("model_timeout")

    store.process_news(tmp_path, since=SINCE, analyze=timeout)
    store.observe_news(tmp_path, since=SINCE, items=[article("c", body="신규 합성")])
    assert store.process_news(tmp_path, since=SINCE, analyze=analyze)["done"] == 1
    now += timedelta(days=1)
    for _ in range(2):
        outcome = store.process_news(tmp_path, since=SINCE, analyze=timeout)
        assert outcome["count"] == 1 and outcome["retry_at"] is None
    assert len(batches[0]) == 2 and all(batch[0]["isolated_retry"] for batch in batches[1:])
    now += timedelta(days=2)
    assert store.process_news(tmp_path, since=SINCE, analyze=timeout)["status"] == "idle"
    status = store.news_analysis_status(tmp_path, since=SINCE)
    assert status["analysis_reasons"] == {"model_timeout": 2}
    assert status["analysis_no_retry"] == 2 and status["analysis_retry_scheduled"] == 0
    store.observe_news(
        tmp_path, since=SINCE, items=[article("a", body="보완한 새 본문", stamp=now)]
    )
    assert store.process_news(tmp_path, since=SINCE, analyze=analyze)["done"] == 1


def test_bad_legacy_body_reenters_fetch_queue_once_without_running_a_model(tmp_path, monkeypatch):
    import sqlite3

    from trader.features.ingest import news_analysis_store as store

    earlier = SINCE + timedelta(hours=1)
    now = earlier + timedelta(minutes=10)
    monkeypatch.setattr(store, "now_iso", lambda **kw: now.isoformat(timespec="microseconds"))
    a = article("a", body="합성 뉴스 a")
    no_url = article("b", body="합성 뉴스 b", source="saveticker", url=None)
    store.observe_news(tmp_path, since=SINCE, items=[a, no_url])
    path = tmp_path / "news-analysis.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=0")
        db.execute(
            "UPDATE documents SET status='failed',reason='incomplete_evidence',"
            "attempt=9,retry_at=?",
            ((now + timedelta(days=1)).isoformat(),),
        )
    assert store.process_news(tmp_path, since=SINCE, analyze=lambda docs: 1 / 0)["status"] == "idle"
    status = store.news_analysis_status(tmp_path, since=SINCE)
    assert status["failed"] == 0 and status["waiting_body"] == 2
    assert status["body_reasons"] == {"headline_only": 2}
    assert status["body_retry_scheduled"] == status["body_no_retry"] == 1
    assert status["by_source"]["saveticker"]["body_no_retry"] == 1
    (item,) = store.waiting_news(tmp_path, since=SINCE, asof=now)
    assert item["id"] == "a" and item["rejected_sha256"]
    unchanged = store.observe_news(
        tmp_path, since=SINCE, items=[{**item, "received_at": now, "body": a["body"]}]
    )
    assert unchanged["unchanged"] == 1 and unchanged["revisions"] == 0
    assert store.waiting_news(tmp_path, since=SINCE, asof=now + timedelta(minutes=1)) == []
    now += timedelta(hours=13)
    (retry,) = store.waiting_news(tmp_path, since=SINCE, asof=now)
    store.observe_news(
        tmp_path, since=SINCE, items=[{**retry, "received_at": now, "body": "실제 합성 전문"}]
    )
    assert store.process_news(tmp_path, since=SINCE, analyze=analyze)["done"] == 1
    late = store.observe_news(
        tmp_path, since=SINCE, items=[{**item, "received_at": now, "body": a["body"]}]
    )
    assert late["stale"] == 1
    assert store.news_analysis_status(tmp_path, since=SINCE)["done"] == 1


def test_known_nonarticles_wait_for_source_at_observation_and_respect_access_refusal(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(
        tmp_path,
        since=SINCE,
        items=[
            article("a", body="합성 뉴스 a"),
            article("b", body="합성 매체 저작권자 © AI 학습 및 활용 금지"),
        ],
    )
    state = store.news_analysis_status(tmp_path, since=SINCE)
    assert state["pending"] == 0 and state["waiting_body"] == 2
    assert {r["id"] for r in store.waiting_news(tmp_path, since=SINCE, asof=SINCE)} == {"a"}
    assert state["body_retry_scheduled"] == state["body_no_retry"] == 1


def test_source_without_relevant_text_is_a_body_wait_in_the_job_result(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(tmp_path, since=SINCE, items=[article("a", body="혼합 양식 안내 원문")])
    outcome = store.process_news(
        tmp_path, since=SINCE, analyze=lambda docs: {docs[0]["id"]: {"error": "no_evidence"}}
    )
    assert outcome["status"] == "done" and outcome["waiting_body"] == 1
    assert outcome["failed"] == outcome["done"] == 0
    status = store.news_analysis_status(tmp_path, since=SINCE)
    assert status["body_reasons"] == {"no_evidence": 1}
    assert status["failed"] == 0 and status["body_retry_scheduled"] == 1


def test_native_saveticker_partial_and_subscription_text_wait_for_the_full_article(tmp_path):
    from trader.features.ingest import news_analysis_store as store

    store.observe_news(
        tmp_path,
        since=SINCE,
        items=[
            article(
                "extract", source="saveticker", body="첫 문단입니다.\n[중략]\n마지막 문단입니다."
            ),
            article("restricted", source="saveticker", body="첫 문단입니다.\n구독 후 계속 읽기"),
        ],
    )
    counts = store.news_analysis_status(tmp_path, since=SINCE)
    assert counts["body_reasons"] == {"partial_body": 1, "access_denied": 1}
    assert counts["pending"] == 0
    assert [row["id"] for row in store.waiting_news(tmp_path, since=SINCE, asof=SINCE)] == [
        "extract"
    ]


def test_provider_backoff_does_not_reset_isolated_attempt(tmp_path, monkeypatch):
    from trader.features.ingest import news_analysis_store as store
    from trader.features.ingest.news_analysis_model import NewsAnalysisError

    now = SINCE + timedelta(hours=1)
    monkeypatch.setattr(store, "now_iso", lambda **kw: now.isoformat(timespec="microseconds"))
    store.observe_news(tmp_path, since=SINCE, items=[article("a", body="합성 본문")])
    attempts = []

    def model(items):
        attempts.append([item["isolated_retry"] for item in items])
        if len(attempts) == 2:
            raise NewsAnalysisError("model_budget")
        return {item["id"]: {"error": "incomplete_evidence"} for item in items}

    first = store.process_news(tmp_path, since=SINCE, analyze=model)
    now = datetime.fromisoformat(first["retry_at"])
    blocked = store.process_news(tmp_path, since=SINCE, analyze=model)
    assert blocked["reason"] == "model_budget"
    assert store.news_analysis_status(tmp_path, since=SINCE)["analysis_reasons"] == {
        "model_budget": 1
    }
    assert store.process_news(tmp_path, since=SINCE, analyze=model)["reason"] == "provider_backoff"
    now = datetime.fromisoformat(blocked["retry_at"]) + timedelta(seconds=1)
    store.observe_news(tmp_path, since=SINCE, items=[article("b", stamp=now, body="다른 기사")])
    final = store.process_news(tmp_path, since=SINCE, analyze=model)
    assert attempts == [[False], [True], [True]]
    assert final["retry_at"] is None
    assert store.process_news(tmp_path, since=SINCE, analyze=analyze)["done"] == 1


def test_legacy_cache_preserves_single_article_retry_and_suspended_results(tmp_path, monkeypatch):
    import sqlite3

    from trader.features.ingest import news_analysis_store as store

    now = SINCE + timedelta(hours=1)
    monkeypatch.setattr(store, "now_iso", lambda **kw: now.isoformat(timespec="microseconds"))
    store.observe_news(tmp_path, since=SINCE, items=[article(k, body=k + " 원문") for k in "ab"])
    with sqlite3.connect(tmp_path / "news-analysis.sqlite3") as db:
        db.execute("PRAGMA user_version=1")
        if "isolated_retry" in {r[1] for r in db.execute("PRAGMA table_info(documents)")}:
            db.execute("ALTER TABLE documents DROP COLUMN isolated_retry")
        db.execute(
            "UPDATE documents SET status='failed',attempt=1,reason='model_timeout',retry_at=? "
            "WHERE body='a 원문'",
            (SINCE.isoformat(),),
        )
        db.execute(
            "UPDATE documents SET status='failed',attempt=2,reason='incomplete_evidence',"
            "retry_at=NULL WHERE body='b 원문'"
        )
    seen = []

    def model(items):
        seen.extend(items)
        return analyze(items)

    assert store.process_news(tmp_path, since=SINCE, analyze=model)["done"] == 1
    assert [item["isolated_retry"] for item in seen] == [True]
    assert store.news_analysis_status(tmp_path, since=SINCE)["analysis_no_retry"] == 1
    with sqlite3.connect(tmp_path / "news-analysis.sqlite3") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
