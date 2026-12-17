"""계좌·시장별 현물 정책. 미설정은 기존 정책, 저장값 손상은 선택 무효로 처리한다."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from itertools import product
from typing import Any
from uuid import UUID, uuid4

from trader.kernel.execution.types import EXEC_KEY_STALE, OPEN_STATUSES
from trader.kernel.ledger import control

# 직접 선택 16개와 AI 자동 선택의 계좌별 상한 4개만 허용한다(정량 대조군·기존 6안 제외).
CHOICES = (
    {"legacy"}
    | {f"auto-{pct}-{mode}" for pct, mode in product((5, 10), ("pass", "force"))}
    | {
        "-".join(parts)
        for parts in product(("short", "mid"), ("flat", "half"), ("5", "10"), ("pass", "force"))
    }
)


class Conflict(Exception):
    """조회 후 선택이 바뀌었거나 기존 주문이 남아 정책을 전환할 수 없다."""


def _key(account_id: str, market: str) -> str:
    return f"spot_strategy:{market}:{account_id}"


def _identity(account: Any) -> dict:
    return {
        "env": getattr(account, "env", None),
        "registered_at": getattr(account, "registered_at", None),
    }


def load(conn: sqlite3.Connection, account_id: str, market: str, *, account=None) -> dict:
    """세대·변경 시각과 정책을 한 번에 읽는다. 계좌를 받으면 재등록·환경 변경도 감지한다."""
    row = conn.execute(
        "SELECT value FROM control WHERE key=?", (_key(account_id, market),)
    ).fetchone()
    if row is None:
        return {"strategy": "legacy", "revision": "", "changed_at": None, "reason": None}
    raw = row["value"]
    try:
        data = json.loads(raw)
        choice = data["strategy"]
        if (
            choice in CHOICES
            and data["allow_force"] is choice.endswith("-force")
            and isinstance(data["revision"], str)
            and len(data["revision"]) == 32
            and UUID(hex=data["revision"]).version == 4
            and isinstance(data["reason"], str)
            and data["reason"].strip()
            and datetime.fromisoformat(data["changed_at"]).tzinfo == UTC
            and (account is None or all(data[k] == v for k, v in _identity(account).items()))
        ):
            return data
    except (ValueError, KeyError, TypeError):
        pass
    # 손상된 값도 조회 후 다른 쓰기가 일어났으면 복구로 덮어쓰지 않는다.
    digest = hashlib.sha256(str(raw).encode()).hexdigest()
    return {"strategy": "invalid", "revision": digest, "changed_at": None, "reason": None}


def read(conn: sqlite3.Connection, account_id: str, market: str, *, account=None) -> str:
    return load(conn, account_id, market, account=account)["strategy"]


def revision(conn: sqlite3.Connection, account_id: str, market: str, *, account=None) -> str:
    return load(conn, account_id, market, account=account)["revision"]


def changed_at(
    conn: sqlite3.Connection, account_id: str, market: str, *, account=None
) -> str | None:
    return load(conn, account_id, market, account=account)["changed_at"]


def blocker(conn: sqlite3.Connection, account_id: str, market: str, now: datetime) -> str | None:
    """일반 현물 주문·승인·전송 대기 예약을 확인한다. 자동 취소나 만료 처리는 하지 않는다."""
    if conn.execute(
        "SELECT 1 FROM orders WHERE account_id=? AND market=? AND asset='stock' "
        "AND origin IN ('llm','rebalance','reprice') "
        f"AND status IN ({','.join('?' * len(OPEN_STATUSES))}) LIMIT 1",
        (account_id, market, *OPEN_STATUSES),
    ).fetchone():
        return "미결 주문이 있습니다. 체결·취소 결과를 확인한 뒤 변경하세요."
    # 승인 선점 후 브로커 응답 전에는 이미 approved 이며 실행 키에 주문이 아직 없다.
    approvals = conn.execute(
        "SELECT CASE WHEN json_valid(a.order_json) THEN "
        "upper(json_extract(a.order_json,'$.market')) END AS market "
        "FROM approvals a LEFT JOIN exec_locks k ON k.approval_id=a.id "
        "WHERE a.account_id=? AND COALESCE(a.origin,'llm') IN ('llm','rebalance','reprice') "
        "AND (a.status='pending' OR (k.key IS NOT NULL AND k.order_id IS NULL "
        "AND (a.status='approved' OR k.sent_at IS NOT NULL)))",
        (account_id,),
    )
    if any(row["market"] not in ("KR", "US") or row["market"] == market for row in approvals):
        return "승인 대기 또는 집행 중인 주문이 있습니다. 처리가 끝난 뒤 변경하세요."
    if conn.execute(
        "SELECT 1 FROM buy_reservations r JOIN exec_locks k ON k.key=r.key "
        "WHERE r.account_id=? AND r.market=? AND k.order_id IS NULL "
        "AND (k.sent_at IS NOT NULL OR (k.approval_id IS NULL AND k.created_at>=?)) LIMIT 1",
        (account_id, market, (now - EXEC_KEY_STALE).isoformat()),
    ).fetchone():
        return "매수 주문을 처리하고 있습니다. 결과를 확인한 뒤 변경하세요."
    return None


def save(
    conn: sqlite3.Connection,
    account_id: str,
    market: str,
    choice: str,
    *,
    expected_revision: str,
    reason: str,
    actor: str,
    now: datetime,
    allow_force: bool = False,
    account=None,
) -> dict:
    """이전 선택 검증·주문 대조·정책 교체·감사 이력을 한 트랜잭션으로 처리한다."""
    if choice not in CHOICES or not reason.strip():
        raise ValueError("지원하는 현물 정책과 변경 사유를 입력하세요.")
    if choice.endswith("-force") is not allow_force:
        raise ValueError("전원 관망 시 조건부 편입에는 별도 동의가 필요합니다.")
    key = _key(account_id, market)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = load(conn, account_id, market, account=account)
        if old["revision"] != expected_revision:
            raise Conflict("다른 화면에서 정책을 변경했습니다. 최신 상태를 다시 확인하세요.")
        if old["strategy"] == choice:
            return old
        if why := blocker(conn, account_id, market, now):
            raise Conflict(why)
        at = now.astimezone(UTC).isoformat()
        new = {
            "strategy": choice,
            "revision": uuid4().hex,
            "changed_at": at,
            "reason": reason.strip(),
            "allow_force": allow_force,
            **_identity(account),
        }
        conn.execute(
            "INSERT INTO control(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) "
            "DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (key, json.dumps(new, ensure_ascii=False), at),
        )
        control.log_change(conn, channel="web", actor=actor, key=key, old=old, new=new, at=at)
        return new
