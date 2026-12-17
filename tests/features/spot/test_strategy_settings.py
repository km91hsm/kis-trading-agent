"""현물 정책 선택은 해당 계좌·시장에만, 기존 주문·모드와 독립적으로 적용한다."""

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tests.features.conftest import AUTH, web_client
from trader.features.evaluation.policy_sim import BOOKS, CONTROLS
from trader.features.spot import strategy
from trader.features.spot.feature import FEATURE
from trader.kernel.execution import ledger
from trader.kernel.execution.idem import ExecKeyStore
from trader.kernel.ledger import control

NOW = datetime(2026, 12, 16, 4, tzinfo=UTC)
PATH = "/api/settings/spot-strategy"
URL = PATH + "/demo/KR"
KEY = "spot_strategy:KR:demo"
PASS = "short-half-5-pass"
FORCE = "mid-flat-10-force"
BODY = {"strategy": PASS, "reason": "  합성 근거  ", "expected_revision": ""}


@pytest.fixture
def client(project):
    accounts = [
        SimpleNamespace(id="demo", env="paper", markets=["KR", "US"], asset="stock"),
        SimpleNamespace(id="live", env="real", markets=["KR"], asset="stock"),
        SimpleNamespace(id="derivative", env="paper", markets=["KR"], asset="fo"),
    ]
    port = SimpleNamespace(
        accounts=lambda: accounts,
        policy=lambda conn, account: ("approve" if account.env == "real" else "auto", None),
        paused=lambda conn: control.get_flag(conn, "paused", False),
    )
    c = web_client(project, [FEATURE], now=NOW, ports={"accounts": port})
    c.app.state.deps.settings.policy_trial.enabled = True
    return c


def test_default_edit_is_scoped_audited_and_does_not_queue_or_place_orders(client, conn):
    control.set_flag(conn, "paused", True)
    before = client.get(PATH)
    assert before.status_code == 200
    assert before.json()["paused"] is True
    rows = before.json()["selections"]
    assert [r["mode"] for r in rows] == ["auto", "auto", "approve"]
    assert [(r["account_id"], r["market"], r["strategy"]) for r in rows] == [
        ("demo", "KR", "legacy"),
        ("demo", "US", "legacy"),
        ("live", "KR", "legacy"),
    ]
    assert not rows[0]["revision"] and rows[0]["changed_at"] is None
    response = client.patch(URL, json=BODY, headers=AUTH)
    assert response.status_code == 200
    after = client.get(PATH).json()["selections"]
    assert after[1:] == rows[1:]
    assert after[0]["strategy"] == PASS and after[0]["reason"] == "합성 근거"
    assert after[0]["changed_at"] == NOW.isoformat() and after[0]["revision"]
    assert strategy.read(conn, "demo", "KR") == PASS
    assert strategy.revision(conn, "demo", "KR") == after[0]["revision"]
    assert strategy.changed_at(conn, "demo", "KR") == NOW.isoformat()
    log = conn.execute("SELECT * FROM control_log WHERE key=?", (KEY,)).fetchall()
    assert len(log) == 1 and log[0]["channel"] == "web" and log[0]["actor"]
    assert json.loads(log[0]["new"])["strategy"] == PASS
    assert control.get_flag(conn, "paused") is True
    for table in ("account_modes", "orders", "approvals", "job_requests"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_auth_real_confirmation_and_force_consent_are_separate(client, conn):
    url = PATH + "/live/KR"
    body = {**BODY, "strategy": FORCE, "allow_force": True}
    assert client.patch(url, json=body).status_code == 401
    assert client.patch(url, json=body, headers={"Authorization": "Bearer t"}).status_code == 403
    for extra in ({}, {"confirm": "demo"}, {"confirm": "live", "allow_force": False}):
        assert client.patch(url, json=body | extra, headers=AUTH).status_code in (400, 422)
    assert control.get_flag(conn, "spot_strategy:KR:live") is None
    assert client.patch(url, json=body | {"confirm": "live"}, headers=AUTH).status_code == 200
    saved = control.get_flag(conn, "spot_strategy:KR:live")
    assert saved["strategy"] == FORCE and saved["allow_force"] is True


def test_rejects_bad_scope_and_body(client, conn):
    for path in ("/derivative/KR", "/live/US", "/other/KR", "/demo/CN"):
        assert client.patch(PATH + path, json=BODY, headers=AUTH).status_code in (400, 404, 422)
    for extra in (
        {"reason": "  "},
        {"strategy": "A1"},
        {"strategy": "short-quant-5"},
        {"mode": "auto"},
        {"strategy": FORCE, "allow_force": "true"},
    ):
        assert client.patch(URL, json=BODY | extra, headers=AUTH).status_code in (400, 422)
    assert control.get_flag(conn, KEY) is None


def test_all_sixteen_current_variants_and_no_control_books_are_selectable(client):
    revision = ""
    for book in BOOKS[6:]:
        body = BODY | {
            "strategy": book.name,
            "expected_revision": revision,
            "allow_force": book.mode == "force",
        }
        result = client.patch(URL, json=body, headers=AUTH)
        assert result.status_code == 200, book.name
        revision = result.json()["revision"]
    for book in BOOKS[:6] + CONTROLS:
        body = BODY | {"strategy": book.name, "expected_revision": revision}
        assert client.patch(URL, json=body, headers=AUTH).status_code in (400, 422)


def test_stale_edit_rejected_even_after_switch_back_and_trial_off_allows_only_legacy(client):
    original = client.patch(URL, json=BODY, headers=AUTH)
    assert original.status_code == 200
    revision = original.json()["revision"]
    stale = BODY | {"strategy": "legacy"}
    assert client.patch(URL, json=stale, headers=AUTH).status_code == 409
    client.app.state.deps.settings.policy_trial.enabled = False
    assert client.get(PATH).json()["trial_enabled"] is False
    revert = client.patch(URL, json=stale | {"expected_revision": revision}, headers=AUTH)
    assert revert.status_code == 200 and revert.json()["strategy"] == "legacy"
    assert revert.json()["revision"] not in ("", revision)
    body = BODY | {"expected_revision": revert.json()["revision"]}
    assert client.patch(URL, json=body, headers=AUTH).status_code == 409
    client.app.state.deps.settings.policy_trial.enabled = True
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409


def test_corrupt_or_reused_account_selection_never_enables_orders(client, conn):
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 200
    port = client.app.state.deps.ports["accounts"]
    account = port.accounts()[0]
    account.registered_at = NOW.isoformat()
    assert client.get(PATH).json()["selections"][0]["strategy"] == "invalid"
    account.registered_at = None
    account.env = "real"
    assert client.get(PATH).json()["selections"][0]["strategy"] == "invalid"
    account.env = "paper"
    saved = control.get_flag(conn, KEY)
    for broken in (
        None,
        [],
        {},
        saved | {"strategy": FORCE},
        saved | {"strategy": "bad"},
        saved | {"changed_at": ""},
        saved | {"revision": None},
        saved | {"revision": "z" * 32},
    ):
        control.set_flag(conn, KEY, broken)
        assert strategy.read(conn, "demo", "KR") == "invalid"
    conn.execute("UPDATE control SET value='{' WHERE key=?", (KEY,))
    conn.commit()
    row = client.get(PATH).json()["selections"][0]
    assert row["strategy"] == "invalid"
    recovery = BODY | {"strategy": "legacy", "expected_revision": row["revision"]}
    assert client.patch(URL, json=recovery, headers=AUTH).status_code == 200
    assert strategy.read(conn, "demo", "KR") == "legacy"


@pytest.mark.parametrize("status", ["accepted", "partial", "unknown"])
def test_unresolved_orders_block_only_affected_account_market_and_lane(client, conn, status):
    order_id = ledger.insert_order(
        conn,
        decision_id=None,
        account_id="demo",
        ticker="TEST",
        market="KR",
        side="SELL",
        qty=1,
        order_type="market",
        price=None,
        status=status,
        order_no=None,
        message="합성",
        mode="approve",
    )
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    assert client.patch(PATH + "/demo/US", json=BODY, headers=AUTH).status_code == 200
    assert conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()[0] == status
    conn.execute("UPDATE orders SET origin='scalp' WHERE id=?", (order_id,))
    conn.commit()
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 200


def test_pending_and_claimed_but_not_recorded_approval_block_switch(client, conn):
    key = "1|demo|BUY|50_order"
    lock = ExecKeyStore(conn)
    lock.claim(key, now=NOW.isoformat())
    aid = ledger.create_approval(
        conn,
        decision_id=1,
        account_id="demo",
        order={"market": "KR"},
        requested_at=NOW.isoformat(),
        expires_at="2026-12-16T04:30:00+00:00",
        fingerprint="test",
        exec_key=key,
        origin="llm",
    )
    lock.bind(key, approval_id=aid)
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    ledger.decide_approval(conn, aid, "approved", decided_at=NOW.isoformat())
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    lock.mark_sent(key, sent_at=NOW.isoformat())
    assert ledger.decide_approval(conn, aid, "failed", expect="approved")
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    assert client.patch(PATH + "/demo/US", json=BODY, headers=AUTH).status_code == 200
    assert control.get_flag(conn, KEY) is None


def test_unbound_live_reservation_blocks_switch(client, conn):
    lock = ExecKeyStore(conn)
    key = "2|demo|BUY|50_order"
    lock.claim(key, now=NOW.isoformat())
    conn.execute(
        "INSERT INTO buy_reservations(key,account_id,market,ticker,side,amount) "
        "VALUES(?,'demo','KR','TEST','BUY','100')",
        (key,),
    )
    conn.commit()
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    lock.release(key)
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 200


def test_audit_failure_rolls_back_change(client, conn):
    conn.execute(
        "CREATE TRIGGER no_audit BEFORE INSERT ON control_log "
        "BEGIN SELECT RAISE(ABORT, '합성 실패'); END"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="합성 실패"):
        client.patch(URL, json=BODY, headers=AUTH)
    assert control.get_flag(conn, KEY) is None


def test_auto_allocations_limit_cap_and_need_separate_hold_consent(client, conn):
    revision = ""
    for cap in (5, 10):
        for mode in ("pass", "force"):
            choice = f"auto-{cap}-{mode}"
            body = BODY | {"strategy": choice, "expected_revision": revision}
            if mode == "force":
                assert client.patch(URL, json=body, headers=AUTH).status_code == 400
                body["allow_force"] = True
            saved = client.patch(URL, json=body, headers=AUTH)
            assert saved.status_code == 200
            assert control.get_flag(conn, KEY)["strategy"] == choice
            revision = saved.json()["revision"]
    body = BODY | {"strategy": "auto-20-pass", "expected_revision": revision}
    assert client.patch(URL, json=body, headers=AUTH).status_code == 400


def test_damaged_or_unscoped_pending_approval_does_not_allow_switch(client, conn):
    aid = ledger.create_approval(
        conn,
        decision_id=1,
        account_id="demo",
        order={},
        requested_at=NOW.isoformat(),
        expires_at="2026-12-16T04:30:00+00:00",
        fingerprint="test",
    )
    for order in ("{", "{}", '{"market":"zz"}'):
        conn.execute("UPDATE approvals SET order_json=? WHERE id=?", (order, aid))
        conn.commit()
        assert client.patch(URL, json=BODY, headers=AUTH).status_code == 409
    ledger.decide_approval(conn, aid, "rejected", decided_at=NOW.isoformat())
    assert client.patch(URL, json=BODY, headers=AUTH).status_code == 200
