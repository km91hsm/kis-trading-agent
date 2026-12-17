"""런타임 제어 플래그(control 테이블, JSON 값)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from trader.kernel.ledger.db import now_iso


def get_flag(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM control WHERE key = ?", (key,)).fetchone()
    return default if row is None else json.loads(row["value"])


def set_flag(conn: sqlite3.Connection, key: str, value: Any) -> bool:
    """값이 바뀐 경우에만 쓰고 True를 반환한다. 같은 JSON이면 updated_at도 유지한다."""
    cur = conn.execute(
        "INSERT INTO control(key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at "
        "WHERE control.value IS NOT excluded.value",
        (key, json.dumps(value), now_iso()),
    )
    conn.commit()
    return cur.rowcount == 1


def delete_flag(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM control WHERE key = ?", (key,))
    conn.commit()


def log_change(
    conn: sqlite3.Connection,
    *,
    channel: str,
    actor: str | None,
    key: str,
    old: Any,
    new: Any,
    at: str,
) -> int:
    """제어 변경 기록(control_log). old/new 는 JSON 으로 저장하고 None 은 NULL 로 둔다."""
    cur = conn.execute(
        "INSERT INTO control_log(at, channel, actor, key, old, new) VALUES (?, ?, ?, ?, ?, ?)",
        (
            at,
            channel,
            actor,
            key,
            None if old is None else json.dumps(old, ensure_ascii=False),
            None if new is None else json.dumps(new, ensure_ascii=False),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)
