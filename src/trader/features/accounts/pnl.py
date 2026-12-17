"""계좌 현황에 표시할 현물 보유 평가손익과 잔고 시점까지의 누적 매매손익."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal

from trader.kernel.broker._parse import dec


def _positive_amount(value: object) -> Decimal | None:
    # 브로커 잔고가 가격이나 평가액을 누락하면 원장에는 0이 남기도 한다.
    amount = dec(value)
    return amount if amount.is_finite() and amount > 0 else None


def _holding_pnl(positions: list[dict]) -> Decimal | None:
    total = Decimal(0)
    for position in positions:
        qty = position["qty"]
        avg = _positive_amount(position["avg_price"])
        if not isinstance(qty, int) or qty <= 0 or avg is None:
            return None
        value = _positive_amount(position["eval_amount"])
        if value is None:
            price = _positive_amount(position["current_price"])
            if price is None:
                return None
            value = price * qty
        total += value - avg * qty
    return total


def _instant(value: str) -> datetime:
    """오프셋이 없는 예전 원장 시각은 저장 기준인 UTC로 읽는다."""
    at = datetime.fromisoformat(value)
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _matches_balance(held: int, cost: Decimal, position: dict | None) -> bool:
    if position is None:
        return held == 0
    if held != position["qty"]:
        return False
    # _holding_pnl이 이미 검증한 브로커 평단의 마지막 표시 자릿수 반 단위만 허용한다.
    avg = dec(position["avg_price"])
    half_unit = Decimal("0.5").scaleb(min(0, avg.as_tuple().exponent))
    return abs(cost / held - avg) <= half_unit


def _realized_pnl(
    conn: sqlite3.Connection, account_id: str, market: str, as_of: str, since: str | None,
    registered_at: str | None, positions: list[dict],
) -> Decimal | None:
    """현물 전 체결을 발생순으로 읽어 종목별 보유 수량과 잔여 원가를 갱신한다."""
    rows = conn.execute(
        "SELECT f.filled_at, f.observed_at, o.created_at, f.id, COALESCE(f.ticker, o.ticker), "
        "COALESCE(f.side, o.side), f.qty, f.price "
        "FROM orders o JOIN fills f ON f.order_id=o.id AND f.account_id=o.account_id "
        "WHERE o.account_id=? AND o.asset='stock' AND COALESCE(f.market, o.market)=? "
        "AND f.account_registered_at IS ?",
        (account_id, market, registered_at),
    )
    # SQLite의 날짜 함수는 밀리초까지만 구분한다. 같은 시각의 체결은 원장 id 순이다.
    events = []
    unconfirmed: set[str] = set()
    try:
        cutoff = _instant(as_of)
        start = _instant(since) if since is not None else None
        generation = _instant(registered_at) if registered_at is not None else None
        for filled_at, observed_at, ordered_at, fill_id, ticker, side, qty, price in rows:
            at = _instant(filled_at)
            if at > cutoff or (start is not None and at < start):
                continue
            # KIS의 filled_at은 주문 시각이다. 잔고 뒤에 관측한 누적 체결량은 당시 수량을 모른다.
            if observed_at is None or _instant(observed_at) > cutoff:
                unconfirmed.add(ticker)
            if generation is not None and _instant(ordered_at) < generation:
                unconfirmed.add(ticker)
            events.append((at, fill_id, ticker, side, qty, price))
    except ValueError:
        return None

    book: dict[str, tuple[int, Decimal]] = {}
    sold: set[str] = set()
    total = Decimal(0)
    for _, _, ticker, side, qty, raw_price in sorted(events):
        price = _positive_amount(raw_price)
        if not ticker or not isinstance(qty, int) or qty <= 0 or price is None:
            return None
        held, cost = book.get(ticker, (0, Decimal(0)))
        if side == "BUY":
            book[ticker] = (held + qty, cost + price * qty)
            continue
        if side != "SELL" or qty > held:
            return None
        sold.add(ticker)
        sold_cost = cost if qty == held else cost * qty / held
        total += price * qty - sold_cost
        book[ticker] = (held - qty, cost - sold_cost)
    holdings = {p["ticker"]: p for p in positions}
    for ticker in sold:
        if ticker in unconfirmed or not _matches_balance(*book[ticker], holdings.get(ticker)):
            return None
    return total


def account_pnl(
    conn: sqlite3.Connection, account_id: str, market: str, snapshot: dict | None,
    as_of: str | None, since: str | None = None, registered_at: str | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    """(보유 평가손익, 보유 평가손익 + 원장 누적 실현손익). 모두 해당 시장 통화·비용 차감 전."""
    if snapshot is None or snapshot["nav"] is None or as_of is None:
        return None, None
    holding = _holding_pnl(snapshot["positions"])
    if holding is None:
        return None, None
    realized = _realized_pnl(conn, account_id, market, as_of, since, registered_at,
                             snapshot["positions"])
    return holding, holding + realized if realized is not None else None
