import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from trader.kernel.config import LlmSettings
from trader.kernel.ledger import connect
from trader.kernel.session import codex, research_policy

NOW = datetime(2026, 1, 2, 1, tzinfo=UTC)


def _call(db, settings, **kwargs):
    return codex.document_call(
        db,
        settings,
        now=NOW,
        model="test-model",
        policy_hash="a" * 64,
        prompt_hash="b" * 64,
        input_hash="c" * 64,
        schema_hash="d" * 64,
        **kwargs,
    )


def test_document_call_shares_atomic_cap_with_other_calls_and_releases_writer(conn, monkeypatch):
    from trader.kernel.ledger.control import set_flag

    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    settings = SimpleNamespace(llm=LlmSettings())
    set_flag(conn, research_policy.CODEX_CAP_FLAG, 1)
    barrier = threading.Barrier(2)

    def run():
        with closing(connect()) as db:
            barrier.wait(timeout=5)
            try:
                with _call(db, settings) as receipt:
                    assert not db.in_transaction
                    receipt.read_usage(
                        '{"type":"turn.completed","usage":{"input_tokens":8,"output_tokens":3}}'
                    )
                    receipt.result_hash = "e" * 64
            except codex.CodexBudgetExceeded:
                return "denied"
        return "ok"

    # 테스트에서 개별 DB 연결로 크기 1인 공용 상한을 동시에 선점한다.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        outcomes = sorted(f.result(timeout=10) for f in futures)
    assert outcomes == ["denied", "ok"]
    rows = conn.execute("SELECT * FROM research_calls ORDER BY id").fetchall()
    assert [r["counts_toward_cap"] for r in rows] == [1, 0]
    assert (
        rows[0]["status"],
        rows[0]["turn_hash"],
        rows[0]["input_tokens"],
        rows[0]["output_tokens"],
    ) == ("ok", "e" * 64, 8, 3)
    assert "상한" in rows[1]["error"] and rows[1]["status"] == "error"
    assert research_policy.calls_today(conn, NOW) == 1


def test_document_throttle_probes_outside_transaction_and_forbids_model(conn, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    settings = SimpleNamespace(llm=LlmSettings())
    probed = []

    def limits(_settings, now):
        probed.append((now, conn.in_transaction))
        return {"status": "ready", "five_hour": {"used_pct": 99}}

    monkeypatch.setattr(research_policy, "_read_codex_limits", limits)
    with pytest.raises(codex.CodexBudgetExceeded):
        with _call(conn, settings):
            pytest.fail("사용량 조절 한도에서 모델 호출")
    assert probed == [(NOW, False)]
    row = conn.execute("SELECT status,counts_toward_cap,error FROM research_calls").fetchone()
    assert row["counts_toward_cap"] == 0 and row["status"] == "error" and "사용률" in row["error"]


def test_failed_document_validation_stores_only_safe_error_and_tokens(conn, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    with pytest.raises(ValueError, match="PRIVATE"):
        with _call(conn, SimpleNamespace(llm=LlmSettings())) as receipt:
            receipt.read_usage('{"type":"turn.completed","usage":{"input_tokens":17}}')
            raise ValueError("PRIVATE 원문")
    row = conn.execute("SELECT * FROM research_calls").fetchone()
    assert row["status"] == "error" and row["counts_toward_cap"] == 1
    assert row["input_tokens"] == 17 and row["duration_ms"] >= 0
    assert "PRIVATE" not in str(dict(row)) and row["turn_hash"] is None


@pytest.mark.parametrize("candidate", ["e" * 64, "PRIVATE source bytes"])
def test_failed_document_can_keep_only_a_verified_sha256(conn, monkeypatch, candidate):
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    with pytest.raises(ValueError):
        with _call(conn, SimpleNamespace(llm=LlmSettings())) as receipt:
            receipt.result_hash = candidate
            raise ValueError("초안 근거 확인 실패")
    row = conn.execute("SELECT status,turn_hash FROM research_calls").fetchone()
    assert row["status"] == "error"
    assert row["turn_hash"] == (candidate if len(candidate) == 64 else None)


def test_document_success_and_failure_do_not_replace_last_debate(conn, monkeypatch):
    from datetime import timedelta

    from tests.kernel.session.test_research_policy import settings

    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    s = settings()
    with conn:
        conn.execute(
            "INSERT INTO research_calls(provider,policy_hash,input_hash,prompt_hash,schema_hash,"
            "status,error,created_at,duration_ms) VALUES('codex','p','i','p','s','error',?,?,20)",
            ("Codex 비정상 종료(exit=1)", (NOW - timedelta(minutes=5)).isoformat()),
        )
    before = research_policy.status(conn, s, now=NOW)
    assert before["last_call"]["status"] == "error"
    with _call(conn, s):
        pass
    assert research_policy.status(conn, s, now=NOW)["last_call"] == before["last_call"]
    with pytest.raises(ValueError), _call(conn, s):
        raise ValueError("실패")
    after = research_policy.status(conn, s, now=NOW)
    assert after["last_error"] == before["last_error"]
    assert after["last_call"] == before["last_call"]
    assert after["usage"]["calls"] == 3 and after["usage"]["errors"] == 2


def test_migration_recovers_old_debate_history_without_claiming_unrelated_calls(project):
    from tests.kernel.session.test_research_policy import settings
    from trader.kernel.ledger import init_schema
    from trader.kernel.registry import discover
    from trader.kernel.registry.contracts import all_migrations

    migrations = all_migrations(discover())
    with closing(connect()) as db:
        init_schema(db, [m for m in migrations if m.version < 25])
        with db:
            db.execute(
                "INSERT INTO research_policies(research_key,policy_json,policy_hash,"
                "replaced_from_hash,created_at) VALUES('r','{}','p2','p1',?)", (NOW.isoformat(),)
            )
            for policy, schema in [
                ("p1", "s"), ("p2", "s"), ("p3", codex.digest(codex.output_schema())),
                ("unrelated", "s"),
            ]:
                db.execute(
                    "INSERT INTO research_calls(provider,policy_hash,input_hash,prompt_hash,"
                    "schema_hash,status,created_at,duration_ms) VALUES('codex',?,'i','p',?,"
                    "'ok',?,20)", (policy, schema, NOW.isoformat())
                )
        init_schema(db, migrations)
        assert [r[0] for r in db.execute("SELECT purpose FROM research_calls ORDER BY id")] == [
            "debate", "debate", "debate", "unknown"
        ]
        status = research_policy.status(db, settings(), now=NOW)
        assert status["last_call"]["status"] == "ok" and status["usage"]["calls"] == 4


def test_policy_calls_are_separate_from_documents_and_debates_but_share_cap(conn, monkeypatch):
    from tests.kernel.session.test_research_policy import settings
    from trader.kernel.ledger.control import set_flag

    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    s = settings()
    set_flag(conn, research_policy.CODEX_CAP_FLAG, 3)
    with _call(conn, s):
        pass
    with _call(conn, s, purpose="policy") as receipt:
        receipt.read_usage('{"type":"turn.completed","usage":{"input_tokens":17}}')
    with pytest.raises(ValueError), _call(conn, s, purpose="policy"):
        raise ValueError("PRIVATE 원문")
    with pytest.raises(codex.CodexBudgetExceeded), _call(conn, s):
        pytest.fail("공용 상한을 초과한 문서 분석")
    rows = conn.execute("SELECT purpose,error FROM research_calls ORDER BY id").fetchall()
    assert [r["purpose"] for r in rows] == ["document", "policy", "policy", "document"]
    assert rows[2]["error"] == "Codex 정책 평가 호출 실패"
    status = research_policy.status(conn, s, now=NOW)
    assert status["last_call"] is None and status["last_error"] is None
    usage = status["usage"]
    assert usage["calls"] == 3 and usage["input_tokens"] == 17
    assert usage["by_purpose"] == {
        "debate": {"calls": 0, "errors": 0, "blocked": 0},
        "document": {"calls": 1, "errors": 0, "blocked": 1},
        "policy": {"calls": 2, "errors": 1, "blocked": 0},
        "unknown": {"calls": 0, "errors": 0, "blocked": 0},
    }


def test_document_call_cannot_impersonate_debate(conn, monkeypatch):
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    with pytest.raises(ValueError, match="용도"), _call(
        conn, SimpleNamespace(llm=LlmSettings()), purpose="debate"
    ):
        pytest.fail("토론을 가장한 문서 호출")
    assert not conn.execute("SELECT 1 FROM research_calls").fetchone()
