from trader.kernel.cli.boot import boot
from trader.kernel.registry.contracts import all_migrations


def test_boot_ports_has_accounts_and_inputs(project):
    b = boot(ports=True)
    try:
        assert {"accounts", "inputs"} <= set(b.ports)
        assert b.ports["accounts"].accounts() == []
    finally:
        b.conn.close()


def test_spot_owns_its_migrations_and_session_retry_guards():
    from trader.features.spot.feature import FEATURE

    assert FEATURE.tier == "lane" and [m.version for m in FEATURE.migrations] == [6, 9, 19, 23, 26]
    assert [m.owner for m in FEATURE.migrations] == [
        "spot",
        "spot",
        "spot",
        "spot",
        "spot",
    ]  # accounts 와 같은 기능 이름 규약
    assert [k.retry_guard for k in FEATURE.session_kinds] == [True, False]  # analyze 만 차단
    assert [m.version for m in all_migrations([FEATURE])][-1] == 26


def test_spot_declares_scan_analyze_job_queue_kinds_and_schedule():
    from trader.features.spot.feature import FEATURE
    from trader.features.spot.scan_analyze import SCAN_ANALYZE
    from trader.features.spot.settings import ScanAnalyzeSchedule

    assert SCAN_ANALYZE in FEATURE.jobs
    assert {"scan_analyze", "analyze_ticker"} <= {q.kind for q in FEATURE.queue_kinds}
    assert ("schedule", "scan_analyze", ScanAnalyzeSchedule) in [
        (s.file, s.key, s.model) for s in FEATURE.sections
    ]


def test_schedule_template_scan_analyze_and_regime_order(monkeypatch):
    """템플릿의 scan_analyze·regime 값이 모델 기본과 같고, 국면이 5분 앞선다."""
    from pathlib import Path

    import yaml

    from trader.features.regime.settings import RegimeSchedule
    from trader.features.spot.settings import ScanAnalyzeSchedule
    from trader.kernel.platform.bundle import templates_dir

    monkeypatch.setenv("TRADER_HOME", str(Path(__file__).resolve().parents[3]))
    raw = yaml.safe_load(
        (templates_dir() / "config" / "schedule.yaml").read_text(encoding="utf-8")
    )
    assert ScanAnalyzeSchedule(**raw["scan_analyze"]) == ScanAnalyzeSchedule()
    assert RegimeSchedule(**raw["regime"]) == RegimeSchedule()
    assert (raw["regime"]["kr"], raw["scan_analyze"]["kr"]) == ("07:25", "07:30")
    assert raw["regime"]["us"]["time"] == "08:25" and raw["scan_analyze"]["us"]["time"] == "08:30"


def test_upgrade_recovers_failed_local_dates_from_previous_fills_runs(project):
    from trader.kernel.ledger import db, runs
    from trader.kernel.registry import discover

    conn = db.connect()
    migrations = all_migrations(discover())
    try:
        db.init_schema(conn, [m for m in migrations if m.version <= 22])
        for _ in range(2):
            rid = runs.start(conn, "fills_sync")
            runs.finish(
                conn,
                rid,
                "error",
                result={
                    "example": {
                        "account_id": "example",
                        "failed_markets": ["US"],
                        "date": {"KR": "2026-11-28", "US": "2026-11-27"},
                    },
                    "other": {
                        "account_id": "other",
                        "failed_markets": [],
                        "date": {"US": "2026-11-27"},
                    },
                    "error": "합성 조회 실패",
                },
            )
        db.init_schema(conn, migrations)
        rows = conn.execute("SELECT account_id, market, day FROM spot_fill_retries").fetchall()
        assert [tuple(row) for row in rows] == [("example", "US", "2026-11-27")]
    finally:
        conn.close()


def test_upgrade_replays_only_market_identifiable_lookback_reports(project):
    from trader.kernel.ledger import db, runs
    from trader.kernel.registry import discover

    conn = db.connect()
    migrations = all_migrations(discover())

    def report(account, day, failed):
        return {"account_id": account, "date": day, "failed_markets": failed}

    try:
        db.init_schema(conn, [m for m in migrations if m.version <= 22])
        day = "2026-11-27"
        initial = {
            "us-only": report("us-only", {"US": day}, ["US"]),
            "mixed": report("mixed", {"US": day, "KR": day}, ["US"]),
            "other": report("other", {"US": day}, ["US"]),
        }
        runs.finish(conn, runs.start(conn, "fills_sync"), "error", result=initial)
        newer = {
            "us-only": report("us-only", {"US": "2026-11-29"}, []),
            "us-only:lookback": [report("us-only", day, [])],
            "mixed": report("mixed", {"KR": "2026-11-29", "US": "2026-11-29"}, []),
            "mixed:lookback": [
                report("mixed", day, []),
                report("mixed", "2026-11-25", ["US"]),
                report("mixed", "2026-11-26", ["KR"]),
                report("other", day, []),
            ],
        }
        runs.finish(conn, runs.start(conn, "fills_sync"), "error", result=newer)
        db.init_schema(conn, migrations)
        rows = conn.execute(
            "SELECT account_id, day FROM spot_fill_retries ORDER BY account_id, day"
        )
        assert [tuple(row) for row in rows] == [
            ("mixed", "2026-11-25"),
            ("mixed", day),
            ("other", day),
        ]
    finally:
        conn.close()
