"""계좌 현황 조립: 계좌 행(레인·통화·NAV·현금·일일 손익·보유·승인 수)과 통화별 통합 합계.

금액은 원장 TEXT 를 `Decimal` 로 읽어 `str(Decimal)` 로 내보낸다. `*_at` 은 `account_nav.created_at`
(저장 시각 UTC ISO8601) 그대로다. 계좌번호(cano)는 내보내지 않는다."""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from trader.features.accounts.modes import account_mode, mode_source
from trader.features.accounts.pnl import account_pnl
from trader.features.accounts.settings import Account
from trader.features.quotes.api import fx_rate
from trader.kernel.execution import ledger as xledger
from trader.kernel.ledger import control
from trader.kernel.session.run_store import run_date_for

Lane = Literal["spot", "scalp", "fo"]
FX_PAIR = "USDKRW"


def lane_of(settings: Any, account: Account) -> Lane:
    """레인 판정: asset fo → fo, `settings.scalp.accounts` 에 있으면 scalp, 아니면 spot.
    scalp 설정은 덕 타이핑으로 읽는다(accounts 는 레인을 import 하지 않는다)."""
    if account.asset == "fo":
        return "fo"
    scalp_ids = getattr(getattr(settings, "scalp", None), "accounts", None) or ()
    return "scalp" if account.id in scalp_ids else "spot"


def currency_of(account: Account) -> Literal["KRW", "USD"]:
    """markets 가 US 만이면 USD, 그 밖(KR 포함)은 KRW — 혼합 계좌는 행을 나누지 않는다."""
    return "USD" if list(account.markets) == ["US"] else "KRW"


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def _latest_nav(
    conn: sqlite3.Connection, account: Account, market: str, since: str | None,
    *, before: str | None = None,
) -> sqlite3.Row | None:
    sql = (
        "SELECT date, nav, cash, cash_available, created_at FROM account_nav "
        "WHERE account_id=? AND market=? AND account_registered_at IS ? "
    )
    args = [account.id, market, account.registered_at]
    if before is not None:
        sql += "AND date < ? "
        args.append(before)
    row = conn.execute(sql + "ORDER BY date DESC, id DESC LIMIT 1", args).fetchone()
    if row is None or since is None or account.registered_at is not None:
        return row
    # 구버전 웹 등록에는 행별 세대가 없다. 등록·관측 시각을 같은 UTC 순간으로 비교한다.
    try:
        observed = datetime.fromisoformat(row["created_at"])
        registered = datetime.fromisoformat(since)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        return row if observed >= registered else None
    except (TypeError, ValueError):
        return None


@dataclass
class MarketBalance:
    nav_row: sqlite3.Row | None
    positions_count: int
    day_pnl: Decimal | None
    unrealized_pnl: Decimal | None
    total_pnl: Decimal | None


def _balances(
    conn: sqlite3.Connection, accounts: list[Account], now: datetime
) -> dict[tuple[str, str], MarketBalance]:
    # 잔고 갱신·체결 동기화 도중에도 원가와 보유 수량을 같은 SQLite 시점에서 읽는다.
    out = {}
    conn.execute("SAVEPOINT account_overview")
    try:
        for account in accounts:
            legacy = None if account.registered_at else control.get_flag(
                conn, f"account_pnl:{account.id}"
            )
            since = account.registered_at or (legacy["since"] if legacy else None)
            for market in account.markets:
                # 마지막 웹 기록이 삭제이거나 다른 환경이면 지금 읽은 설정과 연결할 근거가 없다.
                if legacy and legacy["env"] != account.env:
                    out[account.id, market] = MarketBalance(None, 0, None, None, None)
                    continue
                row = _latest_nav(conn, account, market, since)
                snap = None
                if since is None:
                    # 옛 원장은 보유 행만 더 최근인 날도 있다. 이때 보유 수만 유효하다.
                    latest = xledger.latest_positions(conn, account.id, market, asset=account.asset)
                    if latest and (latest["nav"] is None or row and latest["date"] == row["date"]):
                        snap = latest
                if row is not None and snap is None:
                    snap = xledger.positions_on(
                        conn, account.id, market, row["date"], asset=account.asset
                    )
                unrealized = total = day_pnl = None
                if row is not None:
                    if account.asset == "stock" and snap and snap["date"] == row["date"]:
                        unrealized, total = account_pnl(
                            conn, account.id, market, snap, row["created_at"], since=since,
                            registered_at=account.registered_at,
                        )
                    today = run_date_for(market, now).isoformat()
                    if row["date"] == today:
                        prev = _latest_nav(conn, account, market, since, before=today)
                        if prev is not None:
                            day_pnl = Decimal(row["nav"]) - Decimal(prev["nav"])
                out[account.id, market] = MarketBalance(
                    row, len(snap["positions"]) if snap else 0, day_pnl, unrealized, total,
                )
        return out
    finally:
        conn.execute("RELEASE account_overview")


def account_rows(
    conn: sqlite3.Connection,
    settings: Any,
    accounts: list[Account],
    *,
    now: datetime,
    paused: bool,
) -> list[dict]:
    """`GET /accounts` 행 목록(계좌 순서 유지)."""
    pending = Counter(a["account_id"] for a in xledger.pending_approvals(conn))
    balances = _balances(conn, accounts, now)
    out = []
    for a in accounts:
        currency = currency_of(a)
        market = "US" if currency == "USD" else "KR"
        primary = balances.get((a.id, market))
        row = primary.nav_row if primary else None
        us_balance = balances.get((a.id, "US")) if currency == "KRW" else None
        us = us_balance.nav_row if us_balance else None
        by_market = {m: balances[a.id, m] for m in a.markets}
        mode, note = account_mode(conn, a)
        out.append(
            {
                "id": a.id,
                "env": a.env,
                "lane": lane_of(settings, a),
                "markets": list(a.markets),
                "currency": currency,
                "mode": mode,
                "mode_note": note,
                "mode_source": mode_source(conn, a.id),
                "paused": paused,
                "nav": _s(Decimal(row["nav"])) if row else None,
                "nav_at": row["created_at"] if row else None,
                "cash": _s(Decimal(row["cash"])) if row else None,
                "cash_available": (
                    _s(Decimal(row["cash_available"]))
                    if row and row["cash_available"] is not None
                    else None
                ),
                "cash_at": row["created_at"] if row else None,
                "usd_nav": _s(Decimal(us["nav"])) if us else None,
                "day_pnl": _s(primary.day_pnl) if primary else None,
                "pnl_by_market": {
                    m: {"unrealized_pnl": _s(b.unrealized_pnl), "total_pnl": _s(b.total_pnl)}
                    for m, b in by_market.items() if a.asset == "stock"
                },
                "positions_count": sum(b.positions_count for b in by_market.values()),
                "pending_approvals": pending.get(a.id, 0),
            }
        )
    return out


def _market_total(
    balances: dict[tuple[str, str], MarketBalance], accounts: list[Account], market: str
) -> dict:
    """시장별 합계. 전체·평가손익은 대상 계좌 중 하나라도 미확인이면 합산하지 않는다."""
    scoped = {a.id: balances[a.id, market] for a in accounts if market in a.markets}
    navs = {k: Decimal(b.nav_row["nav"]) for k, b in scoped.items() if b.nav_row is not None}
    days = [b.day_pnl for b in scoped.values() if b.day_pnl is not None]
    unrealized = [b.unrealized_pnl for b in scoped.values() if b.unrealized_pnl is not None]
    total = [b.total_pnl for b in scoped.values() if b.total_pnl is not None]
    return {
        "nav": str(sum(navs.values())) if navs else None,
        "day_pnl": str(sum(days)) if days else None,
        "accounts": list(navs),
        "unrealized_pnl": (
            str(sum(unrealized)) if scoped and len(unrealized) == len(scoped) else None
        ),
        "total_pnl": str(sum(total)) if scoped and len(total) == len(scoped) else None,
    }


def totals(
    conn: sqlite3.Connection,
    settings: Any,
    accounts: list[Account],
    *,
    now: datetime,
    paused: bool,
) -> dict:
    """`GET /accounts/overview`: KRW·USD 합계를 따로 두고, 환율이 있으면 원화 환산 합계를 더한다.
    파생(fo) 계좌는 통화·의미가 달라 합산에서 뺀다. `by_env`는 모의·실전을 분리한다."""
    spot = [a for a in accounts if lane_of(settings, a) != "fo"]
    quote = fx_rate(settings, conn, FX_PAIR)

    balances = _balances(conn, spot, now)

    def grouped(group: list[Account]) -> dict:
        krw = _market_total(balances, group, "KR")
        usd = _market_total(balances, group, "US")
        fx = None
        if quote is not None:
            rate = Decimal(str(quote["rate"]))
            total = Decimal(krw["nav"] or 0) + Decimal(usd["nav"] or 0) * rate
            fx = {
                "pair": quote.get("pair", FX_PAIR),
                "rate": str(rate),
                "as_of": quote.get("as_of"),
                "converted_total": str(total.quantize(Decimal(1), rounding=ROUND_HALF_UP)),
            }
        return {"krw": krw, "usd": usd, "fx": fx, "paused": paused, "at": now.isoformat()}

    # 이전 클라이언트의 최상위 키는 유지한다. 새 화면은 환경별 합계만 표시한다.
    result = grouped(spot)
    for currency in ("krw", "usd"):
        result[currency] = {k: result[currency][k] for k in ("nav", "day_pnl", "accounts")}
    result["by_env"] = {
        env: grouped([a for a in spot if a.env == env])
        for env in ("paper", "real")
        if any(a.env == env for a in spot)
    }
    return result
