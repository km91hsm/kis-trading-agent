"""계좌가 선택한 장전 신호를 장 마감 무렵 일반 현물 게이트로 전달한다."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from pydantic import Field

from trader.features.spot import ledger as spot_ledger
from trader.features.spot import rules, strategy, strategy_lots, tradability
from trader.features.spot.schemas import Decision
from trader.kernel.broker.ticks import quantize_price
from trader.kernel.config import market_hours
from trader.kernel.config.time import MARKET_TZ
from trader.kernel.execution import ledger as xledger
from trader.kernel.execution.types import OPEN_STATUSES, OrderBookkeepingError
from trader.kernel.ledger import control
from trader.kernel.session import runner

logger = logging.getLogger("trader.spot.strategy")
STAGE = "50_order_ranked"
EXPIRY = "55_order_expiry"
ORDINARY = ("llm", "reprice", "rebalance")


def closing(market: str, now: datetime) -> bool:
    """정규장 마지막 15분. 장 마감 시각과 미국 조기 종료 이후는 제외한다."""
    local = now.astimezone(MARKET_TZ[market])
    end = datetime.combine(
        local.date(), market_hours.market_close(market, local.date()), local.tzinfo
    )
    return market_hours.is_open(market, now) and end - timedelta(minutes=15) <= local < end


def legacy_allowed(ctx, account, market, ticker) -> bool:
    """전환 전 매수한 신규 전략 보유분은 기존 판단·리밸런스가 건드리지 않는다."""
    if strategy.read(ctx.conn, account.id, market, account=account) != "legacy":
        return False
    return not strategy_lots.managed(
        ctx.conn, account.id, market, ticker, registered_at=getattr(account, "registered_at", None)
    )


class RankedDecision(Decision):
    """계좌의 가격·손절·목표가 계산에는 십진수를 그대로 유지한다."""

    limit_price: Decimal = Field(gt=0)
    stop_loss: Decimal = Field(gt=0)
    take_profit: Decimal = Field(gt=0)


@dataclass(frozen=True)
class Entry:
    account_id: str
    market: str
    variant: str
    revision: str
    day: date
    atr: Decimal
    cap: Decimal
    token: str
    decision: Decision
    price: Decimal
    change_pct: float
    exchange: str | None

    def valid(self, ctx, account) -> bool:
        return (
            self.account_id == account.id
            and self.market in account.markets
            and closing(self.market, ctx.now())
            and not ctx.dry_run
            and not runner.is_fake()
            and ctx.ports["regime"].manual_mode(ctx.conn, self.market, ctx.now())
            in ("AUTO", "RISK_ON")
            and not ctx.ports["regime"].killswitch_reason(ctx.conn, account.id)
            and not ctx.paused(ctx.conn)
            and ctx.settings.policy_trial.enabled
            and strategy.revision(ctx.conn, account.id, self.market, account=account)
            == self.revision
            and ctx.policy(ctx.conn, account)[0] in ("auto", "approve")
        )

    def remember(self, ctx, key):
        strategy_lots.remember(
            ctx.conn,
            key,
            self.account_id,
            self.market,
            self.decision.ticker,
            self.day,
            self.variant,
            self.atr,
            self.decision.horizon_days,
            ctx.settings.risk.stop_loss_pct,
            rationale=self.decision.rationale,
        )


def _signal(ctx, account, market, choice):
    if (
        choice["strategy"] in ("legacy", "invalid")
        or not ctx.settings.policy_trial.enabled
        or not ctx.holiday_fn
        or not ctx.ports.get("regime")
        or not ctx.ports.get("evaluation")
        or ctx.dry_run
        or runner.is_fake()
        or ctx.paused(ctx.conn)
    ):
        return None
    now = ctx.now()
    today = now.astimezone(MARKET_TZ[market]).date()
    if not closing(market, now) or ctx.holiday_fn(market, today) is not False:
        return None
    signal = ctx.ports["evaluation"].strategy_signal(
        ctx.conn, market, now, choice["strategy"], ctx.holiday_fn, ctx.settings
    )
    if not signal or not choice["changed_at"]:
        return None
    created = datetime.fromisoformat(signal["created_at"])
    if created <= datetime.fromisoformat(choice["changed_at"]) or created > now:
        return None
    variant = signal["variant"]
    if variant not in strategy.CHOICES or variant.startswith(("auto", "legacy")):
        return None
    horizon, risk, pct, mode = variant.split("-")
    allowed = choice["strategy"]
    auto = allowed.startswith("auto-")
    base = int(pct) / 100
    if (
        (auto and int(pct) > int(allowed.split("-")[1]))
        or (not auto and variant != allowed)
        or (mode == "force" and not choice["allow_force"])
        or signal["hold"] != (5 if horizon == "short" else 20)
        or signal["cap"] != 2 * base
        or signal["weight"] not in ((base, base / 2) if risk == "half" else (base,))
        or len(signal["picks"]) > 2
        or len({pick["ticker"] for pick in signal["picks"]}) != len(signal["picks"])
    ):
        return None
    return signal


def _entry(ctx, account, market, choice, signal, pick, *, limit=None):
    ticker = pick["ticker"]
    variant = signal["variant"]
    if pick["forced"] and not (variant.endswith("-force") and choice["allow_force"]):
        return None
    exchange = None
    if market == "US":
        observed = spot_ledger.exchange_of(ctx.conn, market, ticker)
        if observed and pick.get("exchange") and observed != pick["exchange"]:
            return None
        exchange = pick.get("exchange") or observed
        if exchange not in ("NAS", "NYS", "AMS"):
            return None
        q = ctx.market_client.get_price_us(ticker, exchange)
    else:
        q = ctx.market_client.get_price_kr(ticker)
    if (
        q.ticker != ticker
        or q.market != market
        or not q.price.is_finite()
        or q.price <= 0
        or q.volume <= 0
        or not math.isfinite(q.change_pct)
        or tradability.block_reason(q)
        or not 0 <= (ctx.now() - q.asof).total_seconds() <= 60
    ):
        return None
    px = limit if limit is not None else quantize_price(market, q.price)
    atr = Decimal(str(pick["atr"]))
    stop = px - min(2 * atr, -px * Decimal(str(ctx.settings.risk.stop_loss_pct)))
    target = Decimal(str(pick["target"] or 0))
    if not 0 < stop < min(px, q.price) or not target.is_finite() or target <= max(px, q.price):
        return None
    kind = "전원 관망 시 조건부 편입" if pick["forced"] else "AI 매수"
    label = "단기" if signal["hold"] == 5 else "중기"
    dec = RankedDecision(
        ticker=ticker,
        action="BUY",
        target_weight=signal["weight"],
        order_type="LIMIT",
        limit_price=px,
        stop_loss=stop,
        take_profit=target,
        horizon_days=signal["hold"],
        confidence=0.5,
        rationale=(
            f"{kind} · {label} {signal['hold']}거래일 · {signal['weight']:.1%} · "
            f"목표 {pick['target']} · 지정가 기준 손절 {stop} · "
            f"{pick['reason']} {signal['allocation_reason']}"
        )[:500],
        invalidation_conditions=["고정 손절선 이탈 또는 보유 만기"],
    )
    # 주문 승인 시에도 동일한 신호·설정 세대를 요구한다. 현재 시세는 새로 검증한다.
    raw = json.dumps([choice["revision"], signal, ticker], sort_keys=True, allow_nan=False)
    token = hashlib.sha256(raw.encode()).hexdigest()
    return Entry(
        account.id,
        market,
        variant,
        choice["revision"],
        date.fromisoformat(signal["day"]),
        atr,
        Decimal(str(signal["cap"])),
        token,
        dec,
        q.price,
        q.change_pct,
        exchange,
    )


def run(ctx, market):
    """일반 현물 계좌별 한 차례. 데이터 누락 시 기존 정책이나 정량 1위로 대체하지 않는다."""
    from trader.features.spot import executor

    if not closing(market, ctx.now()) or ctx.dry_run or runner.is_fake():
        return {}
    today = ctx.now().astimezone(MARKET_TZ[market]).date()
    activity = {}
    for account in ctx.accounts:
        if market not in account.markets or getattr(account, "asset", "stock") != "stock":
            continue
        try:
            choice = strategy.load(ctx.conn, account.id, market, account=account)
            if choice["strategy"] == "legacy" or ctx.policy(ctx.conn, account)[0] not in (
                "approve",
                "auto",
            ):
                continue
            key = f"spot_strategy_run:{market}:{account.id}"
            if control.get_flag(ctx.conn, key) == today.isoformat():
                continue
            signal = _signal(ctx, account, market, choice)
            if signal is None:
                activity[account.id] = "유효한 장전 신호 없음"
                continue
            # 마감 15분 동안 매분 시도하거나 거절·승인 만료를 재주문하지 않는다.
            if not control.set_flag(ctx.conn, key, today.isoformat()):
                continue
            events = []
            activity[account.id] = events
            for pick in signal["picks"]:
                entry = _entry(ctx, account, market, choice, signal, pick)
                if not entry or not entry.valid(ctx, account):
                    events.append("시세·정책 확인 불가")
                    continue
                rows = executor.execute(
                    replace(ctx, accounts=[account]),
                    entry.decision,
                    date=today,
                    market=market,
                    price=entry.price,
                    exchange=entry.exchange,
                    dry_run=ctx.dry_run,
                    change_pct=entry.change_pct,
                    extra_note=entry.decision.rationale,
                    ranked_entry=entry,
                )
                events.extend(rows)
        except OrderBookkeepingError:
            raise
        except Exception as exc:
            logger.exception("장전 전략 집행 보류 %s %s", account.id, market)
            activity[account.id] = f"장전 전략 확인 실패 {type(exc).__name__}"
    return activity


def check(ctx, account, entry: Entry, pf, *, stance, trade_block=None):
    """신규 정책의 최초·예약·승인 재검증에 같은 규칙을 적용한다."""
    port = ctx.ports["regime"]
    market = entry.market
    ticker = entry.decision.ticker
    now = ctx.now()
    today = now.astimezone(MARKET_TZ[market]).date()
    risk = ctx.settings.risk
    limits = risk.model_copy(update={"max_positions": min(2, risk.max_positions)})
    start, end = xledger.day_bounds(today, market)
    if not entry.valid(ctx, account):
        trade_block = "정책 변경, 매수 중지 또는 마감"
    elif ctx.conn.execute(
        "SELECT 1 FROM orders o WHERE o.account_id=? AND o.market=? AND o.ticker=? "
        "AND o.asset='stock' AND o.side='SELL' AND o.origin='stop' "
        "AND ((o.created_at>=? AND o.created_at<? AND o.status IN (?,?,?,'filled')) "
        "OR EXISTS(SELECT 1 FROM fills f WHERE f.order_id=o.id AND f.filled_at>=? "
        "AND f.filled_at<?)) LIMIT 1",
        (account.id, market, ticker, start, end, *OPEN_STATUSES, start, end),
    ).fetchone():
        trade_block = "당일 손절·만기 청산 종목 재진입 금지"
    elif ticker in pf.hedge_tickers:
        trade_block = "헤지·현금 운용 상품"
    elif strategy_lots.managed(
        ctx.conn, account.id, market, ticker, registered_at=getattr(account, "registered_at", None)
    ):
        trade_block = "기존 전략 보유·주문"
    elif market == "KR":
        trade_block = trade_block or port.blackout_reason(ctx.conn, ticker, today)
    verdict = rules.evaluate(
        entry.decision,
        pf,
        limits=limits,
        stance=stance,
        market=market,
        price=entry.price,
        today=today,
        ranked=True,
        change_pct=entry.change_pct,
        killswitch=port.killswitch_reason(ctx.conn, account.id),
        trade_block=trade_block,
    )
    if not verdict.approved:
        return verdict
    room = pf.nav * entry.cap - sum(pf.exposure().values())
    qty = min(verdict.adjusted_qty, max(0, int(room / verdict.price)))
    return verdict.model_copy(
        update={
            "approved": qty > 0,
            "adjusted_qty": qty,
            "reasons": [
                entry.decision.rationale,
                *verdict.reasons,
                f"전략 총 한도 {entry.cap:.0%} 적용",
            ],
        }
    )


def recheck(ctx, approval, order):
    """마감·선택·신호·호가·잔고·수량 상한을 검증한다. 승인 시 지정가·수량은 바꾸지 않는다."""
    from trader.features.spot import executor, stance

    market = order["market"]
    ticker = order["ticker"]
    account = executor._account(ctx, approval["account_id"])
    if not account or market not in account.markets or order.get("side") != "BUY":
        return "전략 승인 계좌·방향 불일치"
    choice = strategy.load(ctx.conn, account.id, market, account=account)
    signal = _signal(ctx, account, market, choice)
    pick = next((p for p in (signal or {}).get("picks", []) if p["ticker"] == ticker), None)
    if not pick:
        return "장전 판단 만료 또는 선택 변경"
    limit = Decimal(str(order["price"]))
    entry = _entry(ctx, account, market, choice, signal, pick, limit=limit)
    key = order.get("exec_key") or ""
    if (
        not entry
        or not key.endswith("|" + entry.token)
        or entry.exchange != order.get("exchange")
        or not ctx.conn.execute(
            "SELECT 1 FROM spot_strategy_lots WHERE key=? AND account_id=? "
            "AND market=? AND ticker=?",
            (key, account.id, market, ticker),
        ).fetchone()
    ):
        return "전략 또는 승인 시세 변경"
    today = ctx.now().astimezone(MARKET_TZ[market]).date()
    gates = executor._gates(ctx, market, today, ranked=True)
    pf = executor.build_portfolio(
        ctx.conn,
        ctx.brokers[account.id],
        account,
        market,
        today,
        record=True,
        now=ctx.now(),
        hedge_tickers=gates.excluded,
        theme_of=gates.theme_of,
        sector_of=gates.sector_of,
        regime=ctx.ports["regime"],
        killswitch_pct=ctx.settings.risk.killswitch_drawdown_pct,
        notifier=ctx.notifier,
    )
    qty = int(order["qty"])
    amount = limit * qty
    if pf.pending_buys.get(ticker) != amount or pf.today_order_amount < amount:
        return "승인 매수 예약 불일치"
    del pf.pending_buys[ticker]
    pf.today_order_amount -= amount
    st = stance.decide(xledger.realized_pnl_5d(ctx.conn, account.id, today, market=market))
    verdict = check(ctx, account, entry, pf, stance=st)
    if not verdict.approved or verdict.adjusted_qty < qty:
        return "전략 승인 재검사 거부: " + " · ".join(verdict.reasons)
    return None


def expiry_guard(ctx, account, market, ticker, qty, key):
    """단순 만기에는 승인·일시정지·거래시간을 적용하고 실제 남은 수량을 확인한다."""
    from trader.features.spot import executor

    now = ctx.now()
    today = now.astimezone(MARKET_TZ[market]).date()
    if (
        not account
        or market not in account.markets
        or not closing(market, now)
        or ctx.dry_run
        or ctx.paused(ctx.conn)
        or (ctx.holiday_fn and ctx.holiday_fn(market, today))
    ):
        return "만기 청산 시간 또는 계좌 설정 변경"
    lot = strategy_lots.current(
        ctx.conn, account.id, market, ticker, registered_at=getattr(account, "registered_at", None)
    )
    if (
        not lot
        or lot.qty < qty
        or lot.triggered_day
        or not key
        or not key.endswith(f"|{today.isoformat()}|expiry-{lot.order_id}")
        or xledger.open_orders_today(ctx.conn, account.id, ticker, "SELL", today, market=market)
    ):
        return "전략 잔량·손절·미결 매도 변경"
    positions, _ = executor._balance(ctx.brokers[account.id], market)
    scalp = ctx.ports.get("scalp")
    legs = scalp.open_legs(ctx.state, market, today) if scalp else {}
    available = sum(pos.qty for pos in positions if pos.ticker == ticker)
    if available - legs.get((account.id, ticker), 0) < qty:
        return "만기 청산 가능 잔고 부족"
    return None
