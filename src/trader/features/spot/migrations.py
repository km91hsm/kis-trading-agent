"""spot 원장 마이그레이션 (전역 버전 6·9·19·23·26)."""

import json
import sqlite3
from datetime import date

from trader.kernel.ledger.migrations import Migration


def _recover_failed_fill_days(conn: sqlite3.Connection) -> None:
    """기존 체결 잡이 남긴 시장별 현지 날짜 중, 이후 성공 결과가 없는 날짜를 복구한다."""
    pending: dict[tuple[str, str, str], str] = {}
    for run in conn.execute(
        "SELECT result_json, COALESCE(finished_at, started_at) AS at FROM runs "
        "WHERE kind='fills_sync' AND status IN ('ok','error') AND result_json IS NOT NULL "
        "AND json_valid(result_json) ORDER BY at, id"
    ):
        result = json.loads(run["result_json"])
        if not isinstance(result, dict):
            continue
        for name, value in result.items():
            lookback = name.endswith(":lookback") and isinstance(value, list)
            account = name.removesuffix(":lookback") if lookback else name
            current = result.get(account)
            dates = current.get("date") if isinstance(current, dict) else None
            only_us = isinstance(dates, dict) and dates.keys() == {"US"}
            for report in value if lookback else [value]:
                if not isinstance(report, dict) or report.get("account_id") != account:
                    continue
                failed = report.get("failed_markets")
                if not isinstance(failed, list):
                    continue
                day = report.get("date")
                if isinstance(day, dict):
                    day = day.get("US")
                elif not lookback or not (failed == ["US"] or (not failed and only_us)):
                    # 이전 lookback은 날짜만 남겼다. 두 시장 계좌의 성공은 어느 시장인지 모른다.
                    continue
                if not isinstance(day, str):
                    continue
                try:
                    key = (account, "US", date.fromisoformat(day).isoformat())
                except ValueError:
                    continue
                if "US" in failed:
                    pending[key] = run["at"]
                else:
                    pending.pop(key, None)
    conn.executemany(
        "INSERT INTO spot_fill_retries(account_id, market, day, last_attempt_at) VALUES(?,?,?,?)",
        [(*key, at) for key, at in pending.items()],
    )


MIGRATIONS = (
    Migration(
        6,
        "spot",
        (
            """CREATE TABLE decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                action TEXT NOT NULL,
                target_weight TEXT,
                order_type TEXT,
                limit_price TEXT,
                stop_loss TEXT,
                take_profit TEXT,
                horizon_days INTEGER,
                confidence REAL,
                rationale TEXT,
                data_json TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'llm',
                skipped_debate INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(date, market, ticker)
            )""",
            """CREATE TABLE decision_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_id INTEGER NOT NULL REFERENCES decisions(id),
                round INTEGER NOT NULL,
                action TEXT NOT NULL,
                stop_loss TEXT,
                source TEXT,
                skipped_debate INTEGER NOT NULL DEFAULT 0,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(decision_id, round)
            )""",
            """CREATE TABLE analyst_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_date TEXT NOT NULL,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                role TEXT NOT NULL,
                signal TEXT,
                score REAL,
                confidence REAL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(decision_date, market, ticker, role)
            )""",
            """CREATE TABLE debate_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_date TEXT NOT NULL,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                round INTEGER NOT NULL,
                side TEXT NOT NULL,
                stance TEXT,
                conviction REAL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(decision_date, market, ticker, round, side)
            )""",
            """CREATE TABLE ticker_names (
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                name TEXT NOT NULL,
                source TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (market, ticker)
            )""",
            """CREATE TABLE ticker_exchanges (
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                exchange TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (market, ticker)
            )""",
        ),
        owner="spot",
    ),
    Migration(
        9,
        "spot_triggers",
        (
            """CREATE TABLE triggers (
                id INTEGER PRIMARY KEY,
                account_id TEXT,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT NOT NULL,
                price TEXT,
                decision_id INTEGER,
                created_at TEXT NOT NULL,
                handled_at TEXT,
                session_id TEXT
            )""",
            "CREATE INDEX ix_triggers_open ON triggers(market, ticker, handled_at)",
        ),
        owner="spot",
    ),
    Migration(
        19,
        "spot-debate-lane",
        (
            """CREATE TABLE debate_turns_v19 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_date TEXT NOT NULL,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                round INTEGER NOT NULL,
                side TEXT NOT NULL,
                stance TEXT,
                conviction REAL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                lane TEXT NOT NULL DEFAULT 'a',
                UNIQUE(decision_date, market, ticker, lane, round, side)
            )""",
            "INSERT INTO debate_turns_v19(id, decision_date, market, ticker, lane, round, side, "
            "stance, conviction, data_json, created_at) SELECT id, decision_date, market, "
            "ticker, 'a', round, side, stance, conviction, data_json, created_at "
            "FROM debate_turns",
            "DROP TABLE debate_turns",
            "ALTER TABLE debate_turns_v19 RENAME TO debate_turns",
        ),
        owner="spot",
    ),
    Migration(
        23,
        "spot-fill-retries",
        (
            """CREATE TABLE spot_fill_retries (
                account_id TEXT NOT NULL,
                market TEXT NOT NULL,
                day TEXT NOT NULL,
                last_attempt_at TEXT NOT NULL,
                PRIMARY KEY (account_id, market, day)
            )""",
        ),
        fn=_recover_failed_fill_days,
        owner="spot",
    ),
    Migration(
        26,
        "spot-strategy-lots",
        (
            """CREATE TABLE spot_strategy_lots (
                id INTEGER PRIMARY KEY,
                key TEXT UNIQUE REFERENCES exec_locks(key) ON DELETE CASCADE,
                order_id INTEGER UNIQUE REFERENCES orders(id),
                account_id TEXT NOT NULL,
                market TEXT NOT NULL,
                ticker TEXT NOT NULL,
                day TEXT NOT NULL,
                variant TEXT NOT NULL,
                atr TEXT NOT NULL,
                hold INTEGER NOT NULL CHECK(hold IN (5,20)),
                stop_pct TEXT NOT NULL,
                rationale TEXT,
                checked_day TEXT,
                triggered_day TEXT,
                CHECK((key IS NULL) != (order_id IS NULL))
            )""",
            "CREATE INDEX ix_spot_strategy_lots "
            "ON spot_strategy_lots(account_id,market,ticker,id)",
            # 직접 전송과 승인 모두 동일한 bind를 거친다. 이때부터 키가 재사용돼도 원 주문에 남긴다.
            """CREATE TRIGGER spot_strategy_bind AFTER UPDATE OF order_id ON exec_locks
               WHEN NEW.order_id IS NOT NULL BEGIN
                 UPDATE spot_strategy_lots SET order_id=NEW.order_id, key=NULL WHERE key=NEW.key;
               END""",
            # 만료된 승인·미발송 키를 넘겨받을 때는 지난 요청의 전략을 물려받지 않는다.
            """CREATE TRIGGER spot_strategy_reclaim AFTER UPDATE OF created_at ON exec_locks
               WHEN NEW.order_id IS NULL AND NEW.approval_id IS NULL AND NEW.sent_at IS NULL BEGIN
                 DELETE FROM spot_strategy_lots WHERE key=NEW.key;
               END""",
        ),
        owner="spot",
    ),
)
