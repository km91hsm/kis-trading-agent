"""모든 뉴스 출처의 최초 수신, 원문 개정, 전문 분석과 재시도 상태를 보관한다."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from trader.features.ingest.fulltext_web import body_issue
from trader.kernel.ledger import connect, now_iso
from trader.kernel.platform.filelock import locked, release_hold, try_hold
from trader.kernel.session.input_receipts import safe_url

_BATCH_ITEMS = 8
_BATCH_CHARS = 48_000
_BODY_REASONS = frozenset(
    """
    headline_only missing_url unsupported_url unsafe_url access_denied http_error network_error
    robots_denied paywall body_unavailable body_too_large unsupported_type parse_error
    redirect_error aggregator_link timeout rate_limited not_found partial_body
    unreadable_body no_evidence
""".split()
)
_BODY_FAILURES = {
    "partial_body",
    "headline_only",
    "body_unavailable",
    "unreadable_body",
    "no_evidence",
    "access_denied",
}
_ISOLATE = {"model_timeout", "incomplete_evidence", "model_output_invalid"}
_MODEL_ERRORS = frozenset(
    """
    model_auth model_permission model_quota model_rate_limit model_schema model_selection
    model_options model_connection model_timeout model_missing model_budget model_unavailable
    model_output_invalid incomplete_evidence cancelled
""".split()
)
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS articles (
    id TEXT PRIMARY KEY, first_at TEXT NOT NULL, observed_at TEXT NOT NULL,
    metadata TEXT NOT NULL, body_reason TEXT, body_retry_at TEXT, checked_at TEXT
);
CREATE INDEX IF NOT EXISTS articles_since ON articles(first_at);
CREATE TABLE IF NOT EXISTS labels (
    id TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, first_at TEXT NOT NULL,
    PRIMARY KEY (id,kind,value)
);
CREATE TABLE IF NOT EXISTS documents (
    sha256 TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', attempt INTEGER NOT NULL DEFAULT 0,
    reason TEXT, retry_at TEXT, global_failure INTEGER NOT NULL DEFAULT 0,
    analyzed_at TEXT, result TEXT, isolated_retry INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS editions (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, received_at TEXT NOT NULL,
    sha256 TEXT NOT NULL, metadata TEXT NOT NULL, UNIQUE (id,received_at,sha256)
);
CREATE INDEX IF NOT EXISTS editions_latest ON editions(id,received_at DESC,seq DESC);
COMMIT;
"""
# 최신 전문을 먼저 고른 뒤 완료 여부를 확인한다. 새 본문의 분석을 기다리는 동안
# 이전 분석이 현재판으로 표시되거나 목록 재관측이 전문을 지우지 않게 한다.
_CURRENT = """
    FROM articles a
    LEFT JOIN editions e ON e.seq=(SELECT seq FROM editions
        WHERE id=a.id AND received_at<=:asof ORDER BY received_at DESC,seq DESC LIMIT 1)
    LEFT JOIN documents d ON d.sha256=e.sha256
    WHERE a.first_at BETWEEN :since AND :asof
      AND json_extract(a.metadata,'$.origin_id') IS NOT NULL
      AND coalesce(json_extract(e.metadata,'$.published_at'),
                   CASE WHEN e.seq IS NULL THEN json_extract(a.metadata,'$.published_at') END,
                   a.first_at)<=:asof
"""


def _stamp(value: datetime | str) -> str:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.tzinfo is None:
        raise ValueError("뉴스 시각에는 시간대가 필요합니다")
    return stamp.astimezone(UTC).isoformat(timespec="microseconds")


def _json(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _upgrade_body_failures(db):
    """이전 버전에서 분석을 반복하던 불량 본문을 새 수신/원문 조회 대기로 전환한다."""
    if db.execute("PRAGMA user_version").fetchone()[0] != 0:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT sha256,title,body FROM documents WHERE status='failed' AND reason IN "
            "('incomplete_evidence','model_output_invalid','model_timeout')"
        )
        rejected = [
            (reason, digest) for digest, title, body in rows if (reason := body_issue(title, body))
        ]
        db.executemany(
            "UPDATE documents SET status='waiting_body',reason=?,retry_at=NULL,global_failure=0 "
            "WHERE sha256=?",
            rejected,
        )
        db.execute("UPDATE documents SET global_failure=0 WHERE reason='model_timeout'")
        db.execute("PRAGMA user_version=1")


def _upgrade_isolated_retry(db):
    """호출 제한 사유를 표시하면서도 같은 판본의 단독 재시도 상태를 유지한다."""
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "isolated_retry" not in {r[1] for r in db.execute("PRAGMA table_info(documents)")}:
            db.execute("ALTER TABLE documents ADD COLUMN isolated_retry INTEGER NOT NULL DEFAULT 0")
        db.executemany(
            "UPDATE documents SET isolated_retry=1 "
            "WHERE reason=? AND status IN ('failed','running')",
            [(reason,) for reason in _ISOLATE],
        )
        db.execute("PRAGMA user_version=2")


@contextmanager
def _db(root: Path, *, write: bool):
    path = root / "news-analysis.sqlite3"
    if write:
        root.mkdir(parents=True, exist_ok=True)
        with locked(root / "schema.lock", timeout=30):
            db = connect(path)
            try:
                db.executescript(_SCHEMA)
                _upgrade_body_failures(db)
                _upgrade_isolated_retry(db)
            except BaseException:
                db.close()
                raise
    elif path.is_file():
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
    else:
        yield None
        return
    with closing(db):
        ready = db.execute("SELECT 1 FROM sqlite_schema WHERE name='documents'").fetchone()
        yield db if ready else None


def _meta(row: dict) -> dict:
    return {
        "title": str(row.get("title") or ""),
        "publisher": str(row.get("publisher") or row.get("source") or ""),
        "source": str(row.get("source") or row.get("publisher") or ""),
        "url": safe_url(row.get("url")),
        "publisher_url": safe_url(row.get("publisher_url")),
        "alternate_url": safe_url(row.get("alternate_url")),
        "published_at": _stamp(row["published_at"]) if row.get("published_at") else None,
    }


def observe_news(root: Path, *, since: datetime, items: Iterable[dict]) -> dict:
    """최초 관측이 동의 시각 이전이면 식별자와 시각만 남기고 분석에서 제외한다."""
    gate = _stamp(since)
    observed = revisions = unchanged = stale = 0
    with _db(root, write=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for row in items:
            origin_id = str(row.get("id") or "")
            if not origin_id:
                continue
            key = _hash(origin_id)
            stamp = _stamp(row["received_at"])
            rejected = row.get("rejected_sha256")
            if rejected:
                current = db.execute(
                    "SELECT sha256 FROM editions WHERE id=? "
                    "ORDER BY received_at DESC,seq DESC LIMIT 1",
                    (key,),
                ).fetchone()
                if not current or current[0] != rejected:
                    stale += 1
                    continue
            first = min(stamp, _stamp(row.get("first_received_at") or stamp))
            prior = db.execute(
                "SELECT first_at,metadata FROM articles WHERE id=?", (key,)
            ).fetchone()
            if prior:
                first = min(first, prior["first_at"])
            meta = _meta(row) if first >= gate else {}
            previous = json.loads(prior["metadata"]) if prior else {}
            if meta and previous.get("publisher") and meta["publisher"] == meta["source"]:
                meta["publisher"] = previous["publisher"]
            # 재관측에 빠진 대체 URL은 보존한다. 새 URL이 들어오면 HTTP 보류를 해제한다.
            changed_url = any(
                meta.get(k) and meta[k] != previous.get(k)
                for k in ("url", "alternate_url", "publisher_url")
            )
            article_meta = {**previous, **{k: v for k, v in meta.items() if v}}
            if first >= gate:
                article_meta = {**meta, **article_meta, "origin_id": origin_id}
            else:
                article_meta = {}
            db.execute(
                """
                INSERT INTO articles(id,first_at,observed_at,metadata) VALUES(?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET first_at=min(first_at,excluded.first_at),
                    metadata=CASE WHEN excluded.observed_at>=observed_at THEN excluded.metadata
                        ELSE metadata END, observed_at=max(observed_at,excluded.observed_at)
            """,
                (key, first, stamp, _json(article_meta)),
            )
            if first < gate:
                continue
            observed += 1
            if changed_url:
                db.execute(
                    "UPDATE articles SET body_reason=NULL,body_retry_at=NULL,checked_at=NULL "
                    "WHERE id=? AND observed_at=?",
                    (key, stamp),
                )
            ticks = {
                t.strip().upper()
                for t in row.get("tickers") or []
                if isinstance(t, str) and t.strip()
            }
            markets = {
                m for m in [row.get("market"), *(row.get("markets") or [])] if m in ("KR", "US")
            }
            db.executemany(
                "INSERT INTO labels VALUES(?,?,?,?) ON CONFLICT(id,kind,value) "
                "DO UPDATE SET first_at=min(first_at,excluded.first_at)",
                [
                    (key, kind, val, stamp)
                    for kind, vals in (("market", markets), ("ticker", ticks))
                    for val in vals
                ],
            )
            body = row.get("body")
            oversized = row.get("body_reason") == "body_too_large"
            if oversized:
                # 크기 초과 판본이 도착하면 직전 본문의 분석을 최신 결과로 노출하지 않는다.
                body = ""
            elif not isinstance(body, str) or not body.strip():
                reason = row.get("body_reason") or row.get("reason")
                if not reason and not any((meta["url"], meta["alternate_url"])):
                    reason = "missing_url"
                if reason in _BODY_REASONS:
                    db.execute(
                        "UPDATE articles SET body_reason=coalesce(body_reason,?) WHERE id=?",
                        (reason, key),
                    )
                continue
            digest = _hash(_json([key, meta["title"], body]))
            if rejected == digest:
                db.execute(
                    "UPDATE articles SET checked_at=?,body_retry_at=? WHERE id=?",
                    (stamp, _stamp(datetime.fromisoformat(stamp) + timedelta(hours=12)), key),
                )
                unchanged += 1
                continue
            issue = "body_too_large" if oversized else body_issue(meta["title"], body)
            db.execute(
                "INSERT OR IGNORE INTO documents(sha256,title,body,status,reason) "
                "VALUES(?,?,?,?,?)",
                (digest, meta["title"], body, "waiting_body" if issue else "pending", issue),
            )
            cur = db.execute(
                "INSERT OR IGNORE INTO editions(id,received_at,sha256,metadata) VALUES(?,?,?,?)",
                (key, stamp, digest, _json(meta)),
            )
            revisions += cur.rowcount
            if rejected:
                db.execute(
                    "UPDATE articles SET checked_at=NULL,body_reason=NULL,body_retry_at=NULL "
                    "WHERE id=?",
                    (key,),
                )
    return {"observed": observed, "revisions": revisions, "unchanged": unchanged, "stale": stale}


def _labels(db, key: str, asof: str) -> tuple[list[str], list[str]]:
    tags, markets = [], []
    for kind, value in db.execute(
        "SELECT kind,value FROM labels WHERE id=? AND first_at<=? ORDER BY value", (key, asof)
    ):
        (tags if kind == "ticker" else markets).append(value)
    return tags, markets


def _reason(value, allowed, fallback):
    return value if isinstance(value, str) and value in allowed else fallback


def defer_body(
    root: Path, *, item_id: str, reason: str, retry_at, checked_at, rejected_sha256=None
) -> None:
    """획득하지 못한 한 건만 정해진 시각까지 보류한다. None이면 새 링크를 기다린다."""
    stamp = _stamp(checked_at)
    with _db(root, write=True) as db, db:
        db.execute(
            "UPDATE articles SET body_reason=?,body_retry_at=?,checked_at=? WHERE id=? "
            "AND (checked_at IS NULL OR checked_at<=?) "
            "AND (? IS NULL OR ?=(SELECT sha256 FROM editions WHERE id=articles.id "
            "ORDER BY received_at DESC,seq DESC LIMIT 1))",
            (
                _reason(reason, _BODY_REASONS, "body_unavailable"),
                _stamp(retry_at) if retry_at else None,
                stamp,
                _hash(item_id),
                stamp,
                rejected_sha256,
                rejected_sha256,
            ),
        )


def _fetchable(meta: dict) -> bool:
    urls = [url for url in (meta.get("url"), meta.get("alternate_url")) if url]
    if not (meta.get("source") or "").lower().startswith("saveticker"):
        return bool(urls)
    return any(
        urlsplit(url).hostname not in {"saveticker.com", "www.saveticker.com"} for url in urls
    )


def waiting_news(root: Path, *, since: datetime, asof: datetime, limit: int = 20) -> list[dict]:
    """본문을 기다리는 기사 중 공개 URL이 있고 다음 조회 시각이 된 건을 반환한다."""
    bounds = {"since": _stamp(since), "asof": _stamp(asof)}
    out = []
    with _db(root, write=False) as db:
        if db is None or limit < 1:
            return []
        rows = db.execute(
            "SELECT a.*,e.sha256 AS rejected_sha256 "
            + _CURRENT
            + " AND (e.seq IS NULL OR (d.status='waiting_body' AND d.reason<>'access_denied')) "
            "AND a.observed_at<=:asof "
            "AND (a.checked_at IS NULL OR a.body_retry_at<=:asof) "
            "ORDER BY a.checked_at IS NOT NULL, coalesce(a.checked_at,a.first_at),a.id",
            bounds,
        )
        for row in rows:
            meta = json.loads(row["metadata"])
            if not _fetchable(meta):
                continue
            ticks, markets = _labels(db, row["id"], bounds["asof"])
            origin_id = meta.pop("origin_id")
            out.append(
                {
                    **meta,
                    **(
                        {"rejected_sha256": row["rejected_sha256"]}
                        if row["rejected_sha256"]
                        else {}
                    ),
                    "id": origin_id,
                    "item_id": origin_id,
                    "first_received_at": row["first_at"],
                    "received_at": row["observed_at"],
                    "tickers": ticks,
                    "markets": markets,
                    "market": markets[0] if markets else None,
                }
            )
            if len(out) >= limit:
                break
    return out


def news_analysis_status(root: Path, *, since: datetime) -> dict:
    """기사 현재판 기준의 작업 건수와 본문 획득 보류 사유를 집계한다."""
    empty = dict(
        total=0,
        waiting_body=0,
        pending=0,
        running=0,
        done=0,
        failed=0,
        body_retry_scheduled=0,
        body_no_retry=0,
        analysis_retry_scheduled=0,
        analysis_no_retry=0,
    )
    counts = {**empty, "unavailable": 0}
    by_source = {}
    body_reasons, analysis_reasons = Counter(), Counter()
    bounds = {"since": _stamp(since), "asof": now_iso(microseconds=True)}
    with _db(root, write=False) as db:
        if db is not None:
            db.create_function("fetchable", 1, lambda meta: int(_fetchable(json.loads(meta))))
            for state, reason, scheduled, source, n in db.execute(
                "SELECT coalesce(d.status,'waiting_body'), "
                "CASE WHEN e.seq IS NULL THEN a.body_reason "
                "WHEN d.status='waiting_body' AND a.checked_at IS NOT NULL "
                "THEN coalesce(a.body_reason,d.reason) ELSE d.reason END, "
                "CASE WHEN e.seq IS NULL OR d.status='waiting_body' THEN "
                "(coalesce(d.reason,'')<>'access_denied' "
                "AND (a.checked_at IS NULL OR a.body_retry_at IS NOT NULL) "
                "AND fetchable(a.metadata)) ELSE d.retry_at IS NOT NULL END, "
                "json_extract(coalesce(e.metadata,a.metadata),'$.source'),count(*) "
                + _CURRENT
                + " GROUP BY 1,2,3,4",
                bounds,
            ):
                source = source or "unknown"
                family = source.split(":", 1)[0].lower()
                key = family if family in {"saveticker", "naver", "google_rss"} else source
                origin = by_source.setdefault(key, empty.copy())
                for counter in (counts, origin):
                    counter["total"] += n
                    counter[state] += n
                    if state == "waiting_body":
                        counter["body_retry_scheduled" if scheduled else "body_no_retry"] += n
                    elif state == "failed":
                        counter[
                            "analysis_retry_scheduled" if scheduled else "analysis_no_retry"
                        ] += n
                if state == "waiting_body" and reason:
                    body_reasons[reason] += n
                    counts["unavailable"] += n
                elif state == "failed":
                    analysis_reasons[reason or "analysis_error"] += n
    return {
        **counts,
        "body_reasons": dict(body_reasons),
        "analysis_reasons": dict(analysis_reasons),
        "by_source": by_source,
    }


def _next_retry(stamp: str, attempt: int) -> str:
    return _stamp(
        datetime.fromisoformat(stamp) + timedelta(minutes=min(1440, 5 * 2 ** min(9, attempt - 1)))
    )


def _claim(db, bounds):
    tasks = []
    chars = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        blocked = db.execute(
            "SELECT max(retry_at) FROM documents WHERE global_failure=1 AND retry_at>?",
            (bounds["asof"],),
        ).fetchone()[0]
        if blocked:
            return [], {
                "status": "idle",
                "count": 0,
                "reason": "provider_backoff",
                "retry_at": blocked,
            }
        rows = db.execute(
            "SELECT a.id,e.received_at,e.metadata,d.sha256,d.body,d.attempt,d.isolated_retry "
            + _CURRENT
            + " AND (d.status='pending' OR (d.status IN ('running','failed') "
            "AND d.retry_at<=:asof)) "
            "ORDER BY coalesce(d.retry_at,e.received_at),a.id LIMIT :limit",
            {**bounds, "limit": _BATCH_ITEMS},
        )
        for row in rows:
            meta = json.loads(row["metadata"])
            size = len(meta["title"]) + len(row["body"])
            isolate = bool(row["isolated_retry"])
            if tasks and (isolate or chars + size > _BATCH_CHARS):
                break
            ticks, markets = _labels(db, row["id"], bounds["asof"])
            tasks.append(
                (
                    {
                        "id": row["id"],
                        "isolated_retry": isolate,
                        "sha256": row["sha256"],
                        "title": meta["title"],
                        "body": row["body"],
                        "source": meta["source"],
                        "publisher": meta["publisher"],
                        "published_at": meta["published_at"],
                        "received_at": row["received_at"],
                        "tickers": ticks,
                        "market": markets[0] if markets else None,
                        "markets": markets,
                    },
                    row["attempt"] + 1,
                )
            )
            chars += size
            if isolate:
                break
        db.executemany(
            "UPDATE documents SET status='running',attempt=?,retry_at=?,"
            "global_failure=0 WHERE sha256=?",
            [
                (attempt, _next_retry(bounds["asof"], attempt), doc["sha256"])
                for doc, attempt in tasks
            ],
        )
    return tasks, {"status": "idle", "count": 0}


def _complete(value) -> bool:
    if not isinstance(value, dict) or value.get("error"):
        return False
    findings = value.get("findings")
    if not isinstance(findings, list) or not findings:
        return False

    def strings(items):
        return isinstance(items, list) and all(isinstance(s, str) and s for s in items)

    return (
        strings(value.get("tickers", []))
        and all(
            isinstance(f, dict)
            and f.get("kind") in ("summary", "impact", "risk")
            and isinstance(f.get("text"), str)
            and f["text"].strip()
            and strings(f.get("tickers", []))
            and strings(f.get("evidence"))
            and f["evidence"]
            for f in findings
        )
        and any(f["kind"] == "summary" for f in findings)
    )


def process_news(root: Path, *, since: datetime, analyze: Callable[[list[dict]], dict]) -> dict:
    """미처리 뉴스의 생략 없는 전문을 묶어 호출하고 검증한 기사 단위로 완료를 기록한다."""
    gate = _stamp(since)
    if not (root / "news-analysis.sqlite3").is_file():
        return {"status": "idle", "count": 0}
    handle = try_hold(root / "analysis.lock")
    if handle is None:
        return {"status": "idle", "count": 0, "reason": "busy"}
    try:
        with _db(root, write=True) as db:
            tasks, idle = _claim(db, {"since": gate, "asof": now_iso(microseconds=True)})
            if not tasks:
                return idle
            failure = None
            try:
                results = analyze([doc for doc, _ in tasks])
            except Exception as exc:
                failure = exc
                results = getattr(exc, "partial_results", {})
            if not isinstance(results, dict):
                results = {}
            done = waiting = 0
            stamp = now_iso(microseconds=True)
            last_failure = {}
            with db:
                for doc, attempt in tasks:
                    value = results.get(doc["id"])
                    if _complete(value):
                        db.execute(
                            "UPDATE documents SET result=?,status='done',analyzed_at=?,"
                            "reason=NULL,retry_at=NULL WHERE sha256=?",
                            (_json(value), stamp, doc["sha256"]),
                        )
                        done += 1
                        continue
                    if isinstance(value, dict) and value.get("error"):
                        reason = _reason(
                            value["error"], _MODEL_ERRORS | _BODY_FAILURES, "model_output_invalid"
                        )
                        common, retryable = False, True
                    elif failure is not None:
                        reason = _reason(
                            getattr(failure, "code", None), _MODEL_ERRORS, "analysis_error"
                        )
                        common = bool(getattr(failure, "global_failure", True))
                        retryable = bool(getattr(failure, "retryable", True))
                    else:
                        reason, common, retryable = "model_output_invalid", False, True
                    if reason in _BODY_FAILURES:
                        state, retry = "waiting_body", None
                        waiting += 1
                    else:
                        state = "failed"
                        if reason in _ISOLATE and doc["isolated_retry"]:
                            retryable = False
                        retry = _next_retry(stamp, attempt) if retryable else None
                        last_failure = {"reason": reason, "retry_at": retry}
                    db.execute(
                        "UPDATE documents SET status=?,reason=?,global_failure=?,retry_at=?,"
                        "isolated_retry=? WHERE sha256=?",
                        (
                            state,
                            reason,
                            int(common),
                            retry,
                            int(doc["isolated_retry"] or reason in _ISOLATE),
                            doc["sha256"],
                        ),
                    )
            return {
                "status": "failed" if last_failure else "done",
                "count": len(tasks),
                "done": done,
                "failed": len(tasks) - done - waiting,
                "waiting_body": waiting,
                **last_failure,
            }
    finally:
        release_hold(handle)


def analyzed_news(
    root: Path,
    *,
    since: datetime,
    asof: datetime,
    limit: int = 40,
    ticker: str | None = None,
    market: str | None = None,
    ticker_name: str | None = None,
    received_since: datetime | None = None,
    urls: set[str] | None = None,
) -> list[dict]:
    """조회 시점에 수신·판독이 끝난 최신 기사 근거를 시장·종목 기준 필터 뒤 반환한다."""
    bounds = {"since": _stamp(since), "asof": _stamp(asof)}
    rows = []
    with _db(root, write=False) as db:
        if db is None or limit < 1 or urls == set():
            return rows
        from trader.kernel.ledger.names import matches_finding, official_name_pattern

        pattern = official_name_pattern(ticker, market, ticker_name)
        window = ""
        if received_since is not None:
            bounds["window"] = _stamp(received_since)
            window = (
                " AND e.received_at>=:window AND "
                "coalesce(json_extract(e.metadata,'$.published_at'),e.received_at)>=:window "
            )
        if urls is not None:
            bounds["urls"] = _json(sorted(urls))
            window += (
                " AND (json_extract(e.metadata,'$.url') IN (SELECT value FROM json_each(:urls)) "
                "OR json_extract(e.metadata,'$.alternate_url') IN "
                "(SELECT value FROM json_each(:urls))) "
            )
        found = db.execute(
            "SELECT a.id,a.first_at,e.sha256,e.received_at,e.metadata,d.result,d.analyzed_at "
            + _CURRENT
            + " AND d.status='done' AND d.analyzed_at<=:asof "
            + window
            + " ORDER BY e.received_at DESC,e.seq DESC",
            bounds,
        )
        for row in found:
            meta = json.loads(row["metadata"])
            value = json.loads(row["result"])
            findings = value["findings"]
            source_tags, markets = _labels(db, row["id"], bounds["asof"])
            ticks = sorted(
                set(source_tags).union(
                    value.get("tickers") or [], *(f.get("tickers") or [] for f in findings)
                )
            )
            if market and markets and market not in markets:
                continue
            if ticker or market and not markets:
                matchtext = " ".join(
                    [
                        meta["title"],
                        *(f["text"] for f in findings),
                        *(e for f in findings for e in f.get("evidence", [])),
                    ]
                )
                if not matches_finding(
                    {"tickers": ticks, "text": matchtext}, market, ticker, pattern
                ):
                    continue
            rows.append(
                {
                    **meta,
                    "item_id": row["id"],
                    "sha256": row["sha256"],
                    "received_at": row["received_at"],
                    "first_received_at": row["first_at"],
                    "analyzed_at": row["analyzed_at"],
                    "findings": findings,
                    "tickers": ticks,
                    "source_tickers": source_tags,
                    "markets": markets,
                    "market": markets[0] if len(markets) == 1 else None,
                }
            )
            if len(rows) == limit:
                break
    return rows


def analyzed_body(root: Path, *, since: datetime, asof: datetime, sha256: str) -> str | None:
    """지금 조회 가능한 완료 결과와 같은 판본의 기사 전문을 반환한다."""
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        return None
    with _db(root, write=False) as db:
        if db is None:
            return None
        row = db.execute(
            "SELECT d.body "
            + _CURRENT
            + " AND d.status='done' AND d.analyzed_at<=:asof AND d.sha256=:sha LIMIT 1",
            {"since": _stamp(since), "asof": _stamp(asof), "sha": sha256},
        ).fetchone()
        return row[0] if row else None
