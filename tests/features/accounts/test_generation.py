"""같은 계좌 id 재등록 때 과거 환경의 잔고·손익 격리."""

from datetime import UTC, date, datetime
from decimal import Decimal

from trader.features.accounts import accounts_io, overview
from trader.features.accounts.settings import load_accounts
from trader.kernel.config.secrets import Secrets
from trader.kernel.execution import ledger
from trader.kernel.ledger import control, db
from trader.kernel.registry import discover
from trader.kernel.registry.contracts import all_migrations

NOW = datetime(2026, 11, 23, 6, tzinfo=UTC)
OLD = "2026-11-02T01:00:00+00:00"


def row(conn, account):
    return overview.account_rows(conn, None, [account], now=NOW, paused=False)[0]


def flat_snapshot(conn, day, nav, **kwargs):
    ledger.snapshot_positions(
        conn, account_id="shared", d=date.fromisoformat(day), market="KR", positions=[],
        nav=Decimal(nav), cash=Decimal(nav), **kwargs,
    )


def round_trip(conn):
    for side, price in (("BUY", "100"), ("SELL", "120")):
        oid = ledger.insert_order(
            conn, decision_id=None, account_id="shared", ticker="A", market="KR", side=side,
            qty=1, price=None, order_type="MARKET", status="filled", order_no=None, message="",
            mode="auto", created_at=OLD,
        )
        conn.execute(
            "INSERT INTO fills(order_id, account_id, qty, price, filled_at) "
            "VALUES (?, 'shared', 1, ?, ?)", (oid, price, OLD),
        )
    conn.commit()


def test_reregistered_account_reads_only_its_runtime_snapshots_and_fills(conn, tmp_path):
    path = tmp_path / "accounts.yaml"
    path.write_text('accounts:\n  - {id: other, env: paper, cano: "00000000", mode: auto}\n'
                    '  - {id: shared, env: paper, cano: "00000000", mode: auto}\n')
    flat_snapshot(conn, "2026-11-02", "1020")
    round_trip(conn)
    accounts_io.remove_account(path, "shared", conn)
    accounts_io.add_account(path, accounts_io.AccountSpec(id="shared", env="real"))
    new = next(a for a in load_accounts(path, secrets=Secrets()) if a.id == "shared")
    # 재시작 전의 구 데몬은 새 계좌 등록 뒤에도 예전 증권사 계좌로 잔고를 쓸 수 있다.
    flat_snapshot(conn, "2026-11-22", "1020")
    old = row(conn, new)
    assert old["nav"] is None and old["pnl_by_market"]["KR"]["total_pnl"] is None
    flat_snapshot(conn, "2026-11-23", "500", account_registered_at=new.registered_at)
    fresh = row(conn, new)
    assert fresh["nav"] == "500" and fresh["day_pnl"] is None
    assert fresh["pnl_by_market"]["KR"] == {"unrealized_pnl": "0", "total_pnl": "0"}


def test_upgrade_keeps_confirmed_web_account_boundary_after_audit_pruning(tmp_path):
    path = tmp_path / "old.yaml"
    path.write_text('accounts:\n  - {id: shared, env: real, cano: "00000000", mode: "off"}\n')
    account = load_accounts(path, secrets=Secrets())[0]
    with db.connect(tmp_path / "old.db") as conn:
        migrations = all_migrations(discover())
        db.init_schema(conn, [m for m in migrations if m.version <= 20])
        for old, new, at in [
            ({"env": "paper"}, None, "2026-11-10T02:00:00Z"),
            (None, {"env": "real"}, "2026-11-11T02:00:00Z"),
        ]:
            control.log_change(
                conn, key="account:shared", old=old, new=new, at=at, channel="web", actor=None,
            )
        round_trip(conn)
        conn.execute("INSERT INTO account_nav(account_id,date,market,nav,cash,created_at) "
                     "VALUES ('shared','2026-11-02','KR','1020','1020',?)", (OLD,))
        conn.commit()
        db.init_schema(conn, migrations)
        conn.execute("DELETE FROM control_log")
        assert row(conn, account)["nav"] is None
        flat_snapshot(conn, "2026-11-23", "500")
        assert row(conn, account)["pnl_by_market"]["KR"]["total_pnl"] == "0"


def test_legacy_newer_positions_without_nav_keep_count_and_unknown_pnl(conn):
    from tests.features.accounts.conftest import make_account

    flat_snapshot(conn, "2026-11-02", "900")
    conn.execute(
        "INSERT INTO positions_snapshot(account_id,date,market,asset,ticker,qty,avg_price,"
        "current_price,eval_amount,created_at) "
        "VALUES ('shared','2026-11-03','KR','stock','A',1,'10','12','12',?)", (OLD,)
    )
    result = row(conn, make_account("shared", "paper", "off"))
    assert result["positions_count"] == 1
    assert result["pnl_by_market"]["KR"] == {"unrealized_pnl": None, "total_pnl": None}
    conn.execute("DELETE FROM account_nav")
    assert row(conn, make_account("shared", "paper", "off"))["positions_count"] == 1
