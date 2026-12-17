import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from trader.features.saveticker.models import Attachment, Capture, Item
from trader.features.saveticker.store import Store

START = datetime(2026, 1, 10, tzinfo=UTC)
FINDINGS = [{"kind": "outlook", "text": "합성 시장 전망", "tickers": [], "pages": [1]}]


def _attachment(root, content):
    digest = hashlib.sha256(content).hexdigest()
    path = root / "data" / "attachments" / f"{digest}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return Attachment(
        pdf_path=f"attachments/{digest}.pdf", sha256=digest, pages=1, size_bytes=len(content)
    )


def _record(root, day, received, attachment=None, item_id=None):
    Store(root / "data").save(
        Capture(
            stream="news_reports",
            page_url="https://www.saveticker.com/news",
            observed_at=received,
            items=[
                Item(
                    id=item_id or day,
                    report_date=day,
                    kind="report",
                    detail_status="ok" if attachment else "pending",
                    attachment=attachment,
                )
            ],
        )
    )


def _analyze(path):
    assert path.read_bytes().startswith(b"%PDF")
    return {"page_count": 1, "findings": FINDINGS}


def test_read_only_status_and_history_leave_an_empty_root_untouched(tmp_path):
    from trader.features.saveticker import report_store

    assert report_store.report_status(tmp_path) == {
        "total": 0,
        "done": 0,
        "pending": 0,
        "running": 0,
        "failed": 0,
    }
    assert report_store.research_reports(tmp_path, asof=START) == []
    assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
    assert not list(tmp_path.iterdir())


def test_processes_every_historical_hash_latest_date_first_and_survives_pruning(tmp_path):
    from trader.features.saveticker import report_store

    older = _attachment(tmp_path, b"%PDF-a")
    newer = _attachment(tmp_path, b"%PDF-b")
    _record(tmp_path, "2026-01-01", START, older)
    _record(tmp_path, "2026-01-03", START, newer)
    _record(tmp_path, "2026-01-02", START, older)
    # 수집기는 PDF 재확인 직전에 이미 있는 일자의 카드도 pending으로 기록한다.
    _record(tmp_path, "2026-01-03", START + timedelta(seconds=1))
    _record(tmp_path, "2026-01-04", START + timedelta(seconds=2))
    feed = tmp_path / "data/feed.sqlite3"
    contents = feed.read_bytes()
    assert report_store.report_status(tmp_path)["pending"] == 2
    assert report_store.process_one(tmp_path, _analyze)["sha256"] == newer.sha256
    assert report_store.process_one(tmp_path, _analyze)["sha256"] == older.sha256
    assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
    assert feed.read_bytes() == contents
    assert report_store.report_status(tmp_path)["done"] == 2

    # 원본 수집 보관기간이 끝나도 전문 분석의 시점·버전 연결은 다시 쓸 수 있다.
    with closing(sqlite3.connect(feed)) as db, db:
        db.execute("DELETE FROM revisions")
    (tmp_path / "data" / newer.pdf_path).unlink()
    reports = report_store.research_reports(tmp_path, asof=datetime.now(UTC))
    assert [(row["report_date"], row["sha256"]) for row in reports] == [
        ("2026-01-03", newer.sha256),
        ("2026-01-02", older.sha256),
    ]
    assert reports[0]["findings"] == FINDINGS and reports[0]["page_count"] == 1


def test_new_pdf_masks_old_from_receipt_until_analysis_finishes_even_without_sync(tmp_path):
    from trader.features.saveticker import report_store

    old = _attachment(tmp_path, b"%PDF-old")
    _record(tmp_path, "2026-01-09", START, old)
    before_analysis = datetime.now(UTC)
    report_store.process_one(tmp_path, _analyze)
    after_first = datetime.now(UTC)
    assert report_store.research_reports(tmp_path, asof=before_analysis) == []
    (first,) = report_store.research_reports(tmp_path, asof=after_first)
    assert first["sha256"] == old.sha256
    new = _attachment(tmp_path, b"%PDF-new")
    received = datetime.now(UTC)
    _record(tmp_path, "2026-01-09", received, new, item_id="형식이 바뀐 같은 일자 ID")
    assert report_store.research_reports(tmp_path, asof=received) == []
    assert report_store.research_reports(tmp_path, asof=after_first) == [first]
    assert report_store.process_one(tmp_path, _analyze)["sha256"] == new.sha256
    assert report_store.research_reports(tmp_path, asof=received) == []
    (latest,) = report_store.research_reports(tmp_path, asof=datetime.now(UTC))
    assert latest["sha256"] == new.sha256
    assert datetime.fromisoformat(latest["received_at"]) == received
    assert datetime.fromisoformat(latest["analyzed_at"]) >= received


@pytest.mark.parametrize("corrupt", ["hash", "symlink"])
def test_refuses_corrupt_or_external_pdf_and_continues_other_files(tmp_path, corrupt):
    from trader.features.saveticker import report_store

    root = tmp_path / "collector"
    good = _attachment(root, b"%PDF-good")
    bad = _attachment(root, b"%PDF-bad")
    _record(root, "2026-01-01", START, good)
    _record(root, "2026-01-02", START, bad)
    path = root / "data" / bad.pdf_path
    if corrupt == "hash":
        path.write_bytes(b"%PDF-different")
    else:
        outside = tmp_path / "outside.pdf"
        path.rename(outside)
        try:
            path.symlink_to(outside)
        except OSError:
            pytest.skip("심볼릭 링크 생성 권한 없음")
    failure = report_store.process_one(root, lambda _: pytest.fail("무결성 확인 전에 모델 호출"))
    assert failure["status"] == "failed" and failure["sha256"] == bad.sha256
    assert report_store.process_one(root, _analyze)["sha256"] == good.sha256
    assert report_store.process_one(root, _analyze)["status"] == "idle"
    assert report_store.report_status(root)["failed"] == 1


def test_provider_failure_blocks_other_paid_requests_across_worker_restarts(tmp_path):
    from trader.features.saveticker import report_store
    from trader.features.saveticker.report_model import ReportAnalysisError

    def fail(_path):
        raise ReportAnalysisError("model_unavailable") from ValueError("외부 오류에 포함된 원문")

    for day in ("2026-01-01", "2026-01-02"):
        _record(tmp_path, day, START, _attachment(tmp_path, f"%PDF-{day}".encode()))
    failure = report_store.process_one(tmp_path, fail)
    assert failure["status"] == "failed" and "외부 오류" not in str(failure)
    assert failure["reason"] == "model_unavailable" and failure["retry_at"]
    assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
    status = report_store.report_status(tmp_path)
    assert status["failed"] == 1 and status["pending"] == 1


def test_live_worker_excludes_another_paid_request_and_status_is_readable(tmp_path):
    from trader.features.saveticker import report_store

    started, finish = Event(), Event()
    _record(tmp_path, "2026-01-01", START, _attachment(tmp_path, b"%PDF-race"))

    def slow(path):
        started.set()
        assert finish.wait(10)
        return _analyze(path)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(report_store.process_one, tmp_path, slow)
        try:
            assert started.wait(3)
            assert report_store.report_status(tmp_path)["running"] == 1
            assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
        finally:
            finish.set()
        assert first.result()["status"] == "done"


def test_interrupted_claim_is_recoverable_without_immediate_duplicate(tmp_path, monkeypatch):
    from trader.features.saveticker import report_store

    _record(tmp_path, "2026-01-01", START, _attachment(tmp_path, b"%PDF-crash"))
    now = START
    monkeypatch.setattr(report_store, "now_iso", lambda **_: now.isoformat(timespec="microseconds"))

    def interrupt(_path):
        raise SystemExit()

    with pytest.raises(SystemExit):
        report_store.process_one(tmp_path, interrupt)
    assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
    now += timedelta(days=2)
    assert report_store.process_one(tmp_path, _analyze)["status"] == "done"


def test_shared_pdf_uses_newest_report_date_even_if_older_card_refreshed_later(tmp_path):
    from trader.features.saveticker import report_store

    pdf = _attachment(tmp_path, b"%PDF-shared")
    _record(tmp_path, "2026-01-05", START, pdf)
    _record(tmp_path, "2026-01-03", START + timedelta(seconds=1), pdf)
    report_store.process_one(tmp_path, _analyze)
    (report,) = report_store.research_reports(tmp_path, asof=datetime.now(UTC))
    assert report["report_date"] == "2026-01-05"


def test_pdf_removed_while_snapshotting_does_not_block_other_documents(tmp_path, monkeypatch):
    from trader.features.saveticker import report_store

    older = _attachment(tmp_path, b"%PDF-old")
    newer = _attachment(tmp_path, b"%PDF-new")
    _record(tmp_path, "2026-01-01", START, older)
    _record(tmp_path, "2026-01-02", START, newer)
    original_copy = report_store.shutil.copyfileobj

    def raced_copy(src, dst):
        if src.name.endswith(newer.sha256 + ".pdf"):
            raise FileNotFoundError("보관 기간 만료")
        return original_copy(src, dst)

    monkeypatch.setattr(report_store.shutil, "copyfileobj", raced_copy)
    assert report_store.process_one(tmp_path, _analyze)["reason"] == "pdf_missing"
    assert report_store.process_one(tmp_path, _analyze)["sha256"] == older.sha256


def _hold_pdf_in_child(root, started, finish):
    from trader.features.saveticker import report_store

    def hold(path):
        started.put(path.stem)
        if not finish.wait(30):
            raise TimeoutError()
        return _analyze(path)

    return report_store.process_one(root, hold)


def test_three_process_slots_skip_live_sha_even_after_retry_time(tmp_path, monkeypatch):
    import multiprocessing
    from queue import Queue

    from trader.features.saveticker import report_store

    shas = []
    for num in range(1, 5):
        attachment = _attachment(tmp_path, f"%PDF-{num}".encode())
        _record(tmp_path, f"2026-01-0{num}", START, attachment)
        shas.append(attachment.sha256)

    context = multiprocessing.get_context("spawn")
    child_started, child_finish = context.Queue(), context.Event()
    child = context.Process(target=_hold_pdf_in_child, args=(tmp_path, child_started, child_finish))
    child.start()
    local_started, local_finish = Queue(), Event()

    def hold(path):
        local_started.put(path.stem)
        assert local_finish.wait(10)
        return _analyze(path)

    try:
        assert child_started.get(timeout=20) == shas[3]
        # 첫 워커가 아직 살아 있는데 원장에 기록한 재시도 유예시간이 만료된다.
        later = datetime.now(UTC) + timedelta(days=2)
        monkeypatch.setattr(report_store, "now_iso", lambda **_: later.isoformat())
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                workers = [pool.submit(report_store.process_one, tmp_path, hold) for _ in range(2)]
                assert {local_started.get(timeout=3) for _ in workers} == {shas[1], shas[2]}
                assert report_store.report_status(tmp_path)["running"] == 3
                assert report_store.process_one(tmp_path, _analyze) == {
                    "status": "idle",
                    "reason": "busy",
                }
            finally:
                local_finish.set()
            assert all(w.result()["status"] == "done" for w in workers)
        assert report_store.process_one(tmp_path, _analyze)["sha256"] == shas[0]
        assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
    finally:
        child_finish.set()
        child.join(timeout=10)
        if child.is_alive():
            child.terminate()
            child.join()
        child_started.close()
    assert child.exitcode == 0
    assert report_store.report_status(tmp_path)["done"] == 4


def test_prune_protects_queued_pdf_and_revision_until_success(tmp_path):
    import os

    from trader.features.saveticker import report_store
    pdf = _attachment(tmp_path, b"%PDF-synthetic")
    _record(tmp_path, "2026-01-09", START, pdf)
    file = tmp_path / "data" / pdf.pdf_path
    os.utime(file, (START.timestamp(), START.timestamp()))
    source = Store(tmp_path / "data")
    today = (START + timedelta(days=60)).date()
    source.prune(today=today, keep_days=10, analyzed_pdfs=report_store.completed_hashes(tmp_path))
    assert file.is_file() and report_store.report_status(tmp_path)["pending"] == 1
    assert report_store.process_one(tmp_path, _analyze)["status"] == "done"
    source.prune(today=today, keep_days=10, analyzed_pdfs=report_store.completed_hashes(tmp_path))
    assert not file.exists()
    assert report_store.report_status(tmp_path)["done"] == 1


def test_timeout_delays_only_the_affected_pdf(tmp_path):
    from trader.features.saveticker import report_store
    from trader.features.saveticker.report_model import ReportAnalysisError

    def timeout(_path):
        raise ReportAnalysisError("model_timeout")

    older = _attachment(tmp_path, b"%PDF-small")
    newer = _attachment(tmp_path, b"%PDF-long")
    _record(tmp_path, "2026-01-01", START, older)
    _record(tmp_path, "2026-01-02", START, newer)
    failure = report_store.process_one(tmp_path, timeout)
    assert failure["sha256"] == newer.sha256 and failure["retry_at"]
    assert report_store.process_one(tmp_path, _analyze).get("sha256") == older.sha256
    assert report_store.process_one(tmp_path, _analyze)["status"] == "idle"
