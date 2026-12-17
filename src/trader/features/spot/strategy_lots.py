"""신규 현물 전략의 진입 조건과 남은 체결분. 선택 정책을 바꿔도 진입 당시 기준을 쓴다."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from trader.kernel.config.time import MARKET_TZ
from trader.kernel.execution.types import OPEN_STATUSES


def remember(
    conn: sqlite3.Connection,
    key: str,
    account_id: str,
    market: str,
    ticker: str,
    day: date,
    variant: str,
    atr: Decimal,
    hold: int,
    stop_pct: float,
    *,
    rationale: str | None = None,
) -> None:
    """실행 키 선점 뒤 전송 전에 신호일·ATR·보유 기간·손실 한도를 고정한다."""
    if not atr.is_finite() or atr <= 0 or not -1 <= stop_pct < 0:
        raise ValueError("전략 ATR 또는 손실 한도가 유효하지 않습니다.")
    with conn:
        conn.execute(
            "INSERT INTO spot_strategy_lots "
            "(key,account_id,market,ticker,day,variant,atr,hold,stop_pct,rationale) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                account_id,
                market,
                ticker,
                day.isoformat(),
                variant,
                str(atr),
                hold,
                str(stop_pct),
                rationale,
            ),
        )


@dataclass(frozen=True)
class Lot:
    """진입 주문 하나의 잔여 체결. 접수만 확인된 때는 기본 손절만 적용한다."""

    order_id: int
    variant: str
    entry: date
    qty: int
    hold: int
    stop_pct: Decimal
    stop: Decimal | None
    checked_day: str | None
    triggered_day: str | None

    def protection_pct(self, current_pct: float) -> Decimal:
        """장중 즉시 손절 기준은 진입 때보다 완화하지 않는다."""
        return max(self.stop_pct, Decimal(str(current_pct)))


def current(
    conn: sqlite3.Connection,
    account_id: str,
    market: str,
    ticker: str,
    *,
    registered_at: str | None = None,
) -> Lot | None:
    """마지막 진입 후의 매도 체결만 차감한다. 외부·기존 정책 재매수로 수량을 복원하지 않는다.

    신규 진입은 무보유 종목에만 허용한다. 미체결 잔량 만료·취소 뒤에도 실제 체결은 유효하다.
    """
    row = conn.execute(
        "SELECT s.*,o.created_at FROM spot_strategy_lots s JOIN orders o ON o.id=s.order_id "
        "WHERE s.account_id=? AND s.market=? AND s.ticker=? AND o.created_at>=? "
        "AND o.account_id=s.account_id AND o.market=s.market AND o.ticker=s.ticker "
        "AND o.asset='stock' AND o.side='BUY' AND o.origin='llm' AND o.decision_id IS NULL "
        "AND (o.status IN (?,?,?) OR EXISTS(SELECT 1 FROM fills WHERE order_id=o.id)) "
        "ORDER BY s.id DESC LIMIT 1",
        (account_id, market, ticker, registered_at or "", *OPEN_STATUSES),
    ).fetchone()
    if row is None:
        return None
    oid = row["order_id"]
    fills = conn.execute(
        "SELECT qty,price,filled_at FROM fills WHERE order_id=? "
        "AND account_id=? AND market=? AND ticker=? AND side='BUY' ORDER BY filled_at,id",
        (oid, account_id, market, ticker),
    ).fetchall()
    qty = sum(f["qty"] for f in fills)
    stop_pct = Decimal(row["stop_pct"])
    stop = None
    if qty > 0:
        price = sum(f["qty"] * Decimal(f["price"]) for f in fills) / qty
        stop = price - min(2 * Decimal(row["atr"]), -price * stop_pct)
        qty -= conn.execute(
            "SELECT COALESCE(SUM(f.qty),0) FROM orders o JOIN fills f ON f.order_id=o.id "
            "WHERE o.account_id=? AND o.market=? AND o.ticker=? AND o.side='SELL' "
            "AND o.asset='stock' AND f.account_id=o.account_id AND f.market=o.market "
            "AND f.ticker=o.ticker AND f.side=o.side AND (f.filled_at,o.id)>=(?,?)",
            (account_id, market, ticker, fills[0]["filled_at"], oid),
        ).fetchone()[0]
        if qty <= 0:
            return None
    at = fills[0]["filled_at"] if fills else row["created_at"]
    entry = datetime.fromisoformat(at).astimezone(MARKET_TZ[market]).date()
    return Lot(
        oid,
        row["variant"],
        entry,
        qty,
        row["hold"],
        stop_pct,
        stop,
        row["checked_day"],
        row["triggered_day"],
    )


def managed(
    conn: sqlite3.Connection,
    account_id: str,
    market: str,
    ticker: str,
    *,
    registered_at: str | None = None,
) -> bool:
    """접수 후 체결 확인 중이거나 신규 전략 체결분이 남아 있는가."""
    return current(conn, account_id, market, ticker, registered_at=registered_at) is not None


def trigger(conn: sqlite3.Connection, lot: Lot, today: date, bar: dict | None) -> str | None:
    """직전 완성 종가가 손절선 이하라면 체결 확인 전까지 이탈일을 보존한다."""
    if lot.triggered_day or lot.stop is None or not bar:
        return lot.triggered_day
    day = date.fromisoformat(bar["day"])
    close = Decimal(str(bar["close"]))
    if not (lot.entry < day < today and close.is_finite() and close > 0):
        return None
    hit = day.isoformat() if close <= lot.stop else None
    with conn:
        conn.execute(
            "UPDATE spot_strategy_lots SET checked_day=?,triggered_day=? "
            "WHERE order_id=? AND triggered_day IS NULL",
            (today.isoformat(), hit, lot.order_id),
        )
    return hit
