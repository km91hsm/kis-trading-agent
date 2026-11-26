"""수집 PDF 해시별 전문 분석의 작업 상태·근거와 수신 개정 이력을 보관한다."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from trader.kernel.config import KST
from trader.kernel.ledger import connect, now_iso
from trader.kernel.platform.filelock import locked, release_hold, try_hold

_CACHE = "data/report-analysis.sqlite3"
_FEED = "data/feed.sqlite3"
_MAX_WORKERS = 3
_LOCKS = "data/report-analysis-locks"
_SHA256 = re.compile(r"[a-f0-9]{64}")
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS pdf_revisions (
    received_at TEXT NOT NULL, seq INTEGER NOT NULL, report_date TEXT NOT NULL,
    item_id TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(received_at, seq)
);
CREATE TABLE IF NOT EXISTS analyses (
    sha256 TEXT PRIMARY KEY, status TEXT NOT NULL, attempts INTEGER NOT NULL,
    retry_at TEXT, reason TEXT, global_failure INTEGER NOT NULL DEFAULT 0,
    analyzed_at TEXT, result TEXT
);
COMMIT;
"""


class _Revision(NamedTuple):
    received_at: str
    seq: int
    report_date: str
    item_id: str
    sha256: str


class _AttachmentError(ValueError):
    """원본 PDF를 로컬 수집 폴더에서 검증하지 못했다."""


def _local(root: Path, relative: str) -> Path:
    path = root.resolve() / relative
    if path.resolve() != path:
        raise _AttachmentError("unsafe_path")
    return path


def _db_path(root: Path, relative: str) -> Path:
    # SQLite가 직접 여는 보조 파일도 동일한 로컬 경계를 적용한다.
    for suffix in ("-wal", "-shm", "-journal"):
        _local(root, relative + suffix)
    return _local(root, relative)


def _open_readonly(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def _feed_revisions(root: Path) -> list[_Revision]:
    feed = _db_path(root, _FEED)
    if not feed.is_file():
        return []
    # 목록의 pending은 재다운로드 전의 관측이다. 새 PDF 해시가 들어온 수신 시각만
    # 개정 경계로 쓴다. 최신 캡처에 없는 과거 첨부도 빠짐없이 발견한다.
    with closing(_open_readonly(feed)) as db:
        rows = db.execute("""
            SELECT received_at, seq, json_extract(payload,'$.report_date'), item_id,
                   json_extract(payload,'$.attachment.sha256')
            FROM revisions WHERE stream='news_reports'
            AND json_extract(payload,'$.kind')='report'
            AND json_extract(payload,'$.attachment.sha256') IS NOT NULL
        """)
        revisions = []
        for stamp, seq, day, item_id, digest in rows:
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                continue
            try:
                day = date.fromisoformat(day).isoformat()
                received = datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                continue
            if received.tzinfo is None:
                continue
            utc_stamp = received.astimezone(UTC).isoformat(timespec="microseconds")
            revisions.append(_Revision(utc_stamp, seq, day, item_id, digest))
    return revisions


@contextmanager
def _read_cache(root: Path) -> Iterator[sqlite3.Connection | None]:
    path = _db_path(root, _CACHE)
    if not path.is_file():
        yield None
        return
    with closing(_open_readonly(path)) as db:
        db.execute("BEGIN")
        schema_ready = db.execute("SELECT 1 FROM sqlite_schema WHERE name='analyses'").fetchone()
        yield db if schema_ready else None


def _archived(db: sqlite3.Connection) -> list[_Revision]:
    return [
        _Revision(*row)
        for row in db.execute(
            "SELECT received_at,seq,report_date,item_id,sha256 FROM pdf_revisions"
        )
    ]


def completed_hashes(root: Path) -> set[str]:
    """보관 기한이 지나면 원본을 정리해도 되는 처리 완료 PDF."""
    with _read_cache(root) as db:
        if db is None:
            return set()
        return {row[0] for row in db.execute("SELECT sha256 FROM analyses WHERE status='done'")}


def report_status(root: Path) -> dict:
    """원본과 보관 이력의 고유 PDF 수와 현재 처리 상태를 조회한다."""
    hashes = {r.sha256 for r in _feed_revisions(root)}
    counts = {"total": 0, "done": 0, "pending": 0, "running": 0, "failed": 0}
    with _read_cache(root) as db:
        if db is not None:
            hashes.update(row[0] for row in db.execute("SELECT DISTINCT sha256 FROM pdf_revisions"))
            for row in db.execute("SELECT status, count(*) FROM analyses GROUP BY status"):
                counts[row[0]] = row[1]
    counts["total"] = len(hashes)
    counts["pending"] = len(hashes) - counts["done"] - counts["failed"] - counts["running"]
    return counts


def research_reports(root: Path, *, asof: datetime) -> list[dict]:
    """해당 시점까지 수신한 최신 일간 PDF에서, 그때 이미 분석을 완료한 근거를 읽는다."""
    if asof.tzinfo is None:
        raise ValueError("asof에 시간대가 필요합니다")
    cutoff = asof.astimezone(UTC).isoformat(timespec="microseconds")
    day = asof.astimezone(KST).date().isoformat()
    with _read_cache(root) as db:
        if db is None:
            return []
        done = {
            r["sha256"]: r
            for r in db.execute(
                "SELECT sha256,result,analyzed_at FROM analyses "
                "WHERE status='done' AND analyzed_at<=?",
                (cutoff,),
            )
        }
        if not done:
            return []
        revisions = _archived(db) + _feed_revisions(root)
    # 같은 해시의 단순 재수집도 있는 원본에서, asof 시각의 최신 개정을 먼저 고른다.
    # 완료 결과부터 거르면 새 PDF가 준비 중일 때 어제 분석한 구판이 되살아난다.
    seen_days, seen_items = set(), set()
    latest_by_hash = {}
    for revision in sorted(revisions, reverse=True):
        if revision.received_at > cutoff or revision.report_date > day:
            continue
        superseded = revision.report_date in seen_days or revision.item_id in seen_items
        seen_days.add(revision.report_date)
        seen_items.add(revision.item_id)
        if superseded or revision.sha256 not in done:
            continue
        prior = latest_by_hash.get(revision.sha256)
        if prior is None or prior.report_date < revision.report_date:
            latest_by_hash[revision.sha256] = revision
    reports = []
    for revision in sorted(latest_by_hash.values(), key=lambda row: row.report_date, reverse=True):
        row = done[revision.sha256]
        result = json.loads(row["result"])
        reports.append(
            {
                "report_date": revision.report_date,
                "item_id": revision.item_id,
                "received_at": revision.received_at,
                "sha256": revision.sha256,
                "analyzed_at": row["analyzed_at"],
                "page_count": result["page_count"],
                "findings": result["findings"],
            }
        )
    return reports


def _retry_at(stamp: str, attempts: int) -> str:
    minutes = min(1440, 30 * 2 ** min(attempts - 1, 6))
    return (datetime.fromisoformat(stamp) + timedelta(minutes=minutes)).isoformat(
        timespec="microseconds"
    )


def _hold(locks: ExitStack, path: Path) -> bool:
    handle = try_hold(path)
    if handle is None:
        return False
    locks.callback(release_hold, handle)
    return True


def _claim(
    db: sqlite3.Connection, revisions: list[_Revision], stamp: str, *, root: Path, locks: ExitStack
) -> dict:
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT OR IGNORE INTO pdf_revisions VALUES (?,?,?,?,?)", revisions)
        blocked = db.execute(
            "SELECT MAX(retry_at) FROM analyses WHERE global_failure=1 AND retry_at>?", (stamp,)
        ).fetchone()[0]
        if blocked:
            return {"status": "idle", "reason": "provider_backoff", "retry_at": blocked}
        candidates = db.execute(
            """
            SELECT r.sha256, coalesce(a.attempts,0)+1 AS attempt
            FROM pdf_revisions r LEFT JOIN analyses a ON a.sha256=r.sha256
            WHERE r.received_at<=? AND (a.sha256 IS NULL OR (a.status!='done' AND a.retry_at<=?))
            ORDER BY r.report_date DESC,r.received_at DESC,r.seq DESC
        """,
            (stamp, stamp),
        )
        busy_hashes = set()
        for candidate in candidates:
            digest = candidate["sha256"]
            if digest in busy_hashes:
                continue
            if _hold(locks, _local(root, f"{_LOCKS}/{digest}.lock")):
                break
            busy_hashes.add(digest)
        else:
            return {"status": "idle"}
        attempt = candidate["attempt"]
        retry = _retry_at(stamp, attempt)
        # OS 잠금은 모델 실행 전체를 보호한다. 중단 직후 같은 비용이 재발생하지 않도록
        # 분석 전에 다음 요청 가능 시각을 커밋하고, 종료된 프로세스의 건은 그 뒤 회수한다.
        db.execute(
            """
            INSERT INTO analyses(sha256,status,attempts,retry_at) VALUES(?,'running',?,?)
            ON CONFLICT(sha256) DO UPDATE SET status='running', attempts=excluded.attempts,
                retry_at=excluded.retry_at, reason=NULL, global_failure=0
        """,
            (digest, attempt, retry),
        )
        return {"status": "running", "sha256": digest, "attempt": attempt}


def _analyze_verified(root: Path, digest: str, analyze: Callable[[Path], dict]) -> dict:
    source = _local(root, f"data/attachments/{digest}.pdf")
    if not source.is_file():
        raise _AttachmentError("pdf_missing")
    # 수집기가 같은 파일명을 원자 교체하거나 보관 기한 만료로 지워도, 검증한 바이트를
    # 그대로 모델에 전달한다. Windows에서도 PDF 리더가 다시 열 수 있게 핸들을 먼저 닫는다.
    with TemporaryDirectory(dir=_local(root, "data"), prefix=".report-") as temp:
        pdf = Path(temp) / (digest + ".pdf")
        try:
            with source.open("rb") as src, pdf.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        except FileNotFoundError:
            raise _AttachmentError("pdf_missing") from None
        with pdf.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                raise _AttachmentError("pdf_hash_mismatch")
        return analyze(pdf)


def process_one(root: Path, analyze: Callable[[Path], dict]) -> dict:
    """최근 일자부터 고유 PDF 한 건을 분석하고 완료·실패·대기 상태를 반환한다."""
    revisions = _feed_revisions(root)
    path = _db_path(root, _CACHE)
    if not revisions and not path.is_file():
        return {"status": "idle"}
    with ExitStack() as locks:
        if not any(
            _hold(locks, _local(root, f"{_LOCKS}/worker-{slot}.lock"))
            for slot in range(_MAX_WORKERS)
        ):
            return {"status": "idle", "reason": "busy"}
        # 새 파일의 WAL 전환과 스키마 생성만 직렬화한다. 모델 대기는 두 OS 잠금
        # (동시 실행 슬롯·개별 SHA)으로 보호하므로 다른 PDF의 조회·쓰기는 계속된다.
        with locked(_local(root, f"{_LOCKS}/setup.lock"), timeout=30):
            db = locks.enter_context(closing(connect(path)))
            db.executescript(_SCHEMA)
        task = _claim(db, revisions, now_iso(microseconds=True), root=root, locks=locks)
        if task["status"] != "running":
            return task
        digest = task["sha256"]
        try:
            result = _analyze_verified(root, digest, analyze)
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            # 예외 원문에는 문서 본문·경로·모델 출력이 있을 수 있어 분류 코드만 남긴다.
            from trader.features.saveticker.report_model import ReportAnalysisError

            if isinstance(exc, _AttachmentError):
                reason, retryable, common = str(exc), True, False
            elif isinstance(exc, ReportAnalysisError):
                reason, retryable, common = exc.code, exc.retryable, exc.global_failure
            else:
                reason, retryable, common = "analysis_error", True, True
            stamp = now_iso(microseconds=True)
            retry = _retry_at(stamp, task["attempt"]) if retryable else None
            with db:
                db.execute(
                    """
                    UPDATE analyses SET status='failed',reason=?,retry_at=?,global_failure=?
                    WHERE sha256=?
                """,
                    (reason, retry, int(common), digest),
                )
            return {"status": "failed", "sha256": digest, "reason": reason, "retry_at": retry}
        with db:
            db.execute(
                """
                UPDATE analyses SET status='done',result=?,analyzed_at=?,retry_at=NULL
                WHERE sha256=?
            """,
                (payload, now_iso(microseconds=True), digest),
            )
        return {"status": "done", "sha256": digest}
