"""주문 의존성 없는 종가 모의 장부. 수량은 정수, 수수료는 매수와 매도에 절반씩 반영한다."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from itertools import product

import numpy as np

from trader.features.evaluation import shadow
from trader.features.evaluation.policy_signal import HORIZONS
from trader.kernel.execution.costs import round_trip_bp

D = Decimal
ZERO = D(0)


@dataclass(frozen=True)
class Strategy:
    name: str
    horizon: str
    pct: int
    half: bool = False
    mode: str = "pass"


BOOKS = [
    Strategy(f"{label}{i}", "short", pct, mode=label)
    for label in "ABC"
    for i, pct in enumerate((5, 10), 1)
] + [
    Strategy(f"{h}-{risk}-{pct}-{mode}", h, pct, risk == "half", mode)
    for h, risk, pct, mode in product(HORIZONS, ("flat", "half"), (5, 10), ("pass", "force"))
]
AUTO_BOOKS = [
    Strategy(f"auto-{pct}-{mode}", "auto", pct, mode=mode)
    for pct, mode in product((5, 10), ("pass", "force"))
]
VARIANTS = {s.name: s for s in BOOKS if s.mode in {"pass", "force"}}
CHOICES = VARIANTS | {s.name: s for s in AUTO_BOOKS}
CONTROLS = [
    Strategy(f"{h}-quant-{pct}", h, pct, mode="quant") for h, pct in product(HORIZONS, (5, 10))
]


def strategy_for(choice: Strategy, allocation: dict | None) -> Strategy | None:
    """자동 선택만 AI의 기간·위험 방식을 따르고, 비중과 조건부 편입은 양쪽 한도를 지킨다."""
    if choice.horizon != "auto":
        return choice
    name = allocation.get("variant") if isinstance(allocation, dict) else None
    ai = VARIANTS.get(name) if isinstance(name, str) else None
    if not ai:
        return None
    risk = "half" if ai.half else "flat"
    pct = min(choice.pct, ai.pct)
    mode = "force" if choice.mode == ai.mode == "force" else "pass"
    return VARIANTS[f"{ai.horizon}-{risk}-{pct}-{mode}"]


def entry_weight(s: Strategy, breadth: float | None) -> Decimal:
    """시장 폭이 필요한 축소형은 관측값이 없으면 신규 편입하지 않는다."""
    cap = D(s.pct) / 100
    if not s.half:
        return cap
    if type(breadth) not in (int, float) or not 0 <= breadth <= 1:
        return ZERO
    return cap / 2 if breadth >= 0.70 else cap


def _rank(day, horizon, phase="final"):
    return [r for r in day.get(phase, []) if r["horizon"] == horizon]


def _picks(s, day, recovering):
    if day.get("blocked"):
        return []
    if s.mode in {"A", "B", "C"}:
        if day.get("regime") not in {"bull", "neutral", "bear"}:
            return []
        if day["regime"] == "bear" and not day.get("tilt_up") and s.mode != "B":
            if s.mode != "C" or recovering < 2:
                return []
        return day.get("legacy", [])[:2]
    if s.mode == "quant":
        return day[s.horizon][:1]
    ranked = _rank(day, s.horizon)
    buys = [r["ticker"] for r in ranked if r["action"] == "BUY"]
    if not buys and s.mode == "force" and ranked and ranked[0].get("target", 1) is not None:
        return [ranked[0]["ticker"]]
    return buys[:2]


def tradable(bar):
    return bool(
        bar
        and bar.get("tradable")
        and not bar.get("halted")
        and not bar.get("locked")
        and 0 < bar["close"] < math.inf
    )


@dataclass
class Lot:
    qty: Decimal
    paid: Decimal
    stop: Decimal
    mark: Decimal
    due: int
    entry: int
    sell: bool = False


def _book(days, s, market, multiplier, *, stop_pct, trade_risk, loss_stop, drawdown, chase):
    initial = D(100_000_000 if market == "KR" else 100_000)
    cash = peak = prev = initial
    fee = D(round_trip_bp(market) * multiplier) / 20000
    mdd = ZERO
    lots: dict[str, Lot] = {}
    returns, fractions, fills = [], [], []
    invested = pnl = ZERO
    realized = {}
    recovering = 0
    stale = blocked = 0
    killed = False
    for i, d in enumerate(days):
        bars = d["bars"]
        halted_today = set()
        for ticker, lot in list(lots.items()):
            bar = bars.get(ticker)
            if bar and bar.get("adjustment"):
                factor = D(str(bar["adjustment"]))
                lot.qty /= factor
                lot.mark *= factor
                lot.stop *= factor
            if not tradable(bar):
                stale += 1
                continue
            lot.mark = D(str(bar["close"]))
            if lot.sell or i >= lot.due:
                net = lot.mark * lot.qty * (1 - fee)
                cash += net
                invested += lot.paid
                pnl += net - lot.paid
                realized[(lot.entry, ticker)] = float((net - lot.paid) / initial)
                returns.append(float(net / lot.paid - 1))
                fills.append(
                    {
                        "date": d["date"],
                        "ticker": ticker,
                        "side": "SELL",
                        "qty": int(lot.qty) if lot.qty % 1 == 0 else float(lot.qty),
                        "price": str(lot.mark),
                        "reason": "stop" if lot.sell else "expiry",
                    }
                )
                del lots[ticker]
                halted_today.add(ticker)
            elif lot.mark <= lot.stop:
                lot.sell = True
        exposure = sum((lot.qty * lot.mark for lot in lots.values()), ZERO)
        nav = cash + exposure
        if drawdown > 0 and nav <= initial * (1 - drawdown):
            killed = True
        signal = days[i - 1] if i else None
        active = strategy_for(s, signal.get("allocation")) if signal else None
        if active and not killed and nav > prev * (1 + loss_stop):
            cap = D(active.pct) / 100
            size = entry_weight(active, signal.get("breadth"))
            for ticker in _picks(active, signal, recovering):
                if len(lots) >= 2:
                    break
                if ticker in lots or ticker in halted_today:
                    continue
                old = signal["bars"].get(ticker)
                bar = bars.get(ticker)
                if (
                    not tradable(old)
                    or not tradable(bar)
                    or not old.get("atr")
                    or old["change"] is None
                    or old["change"] >= chase
                    or bar["change"] is None
                    or bar["change"] >= chase
                ):
                    blocked += 1
                    continue
                price = D(str(bar["close"]))
                distance = min(2 * D(str(old["atr"])), price * stop_pct)
                budget = min(nav * size, nav * 2 * cap - exposure, cash / (1 + fee))
                qty = int(min(budget / price, nav * trade_risk / distance)) if distance > 0 else 0
                if qty <= 0:
                    blocked += 1
                    continue
                paid = price * qty * (1 + fee)
                cash -= paid
                exposure += price * qty
                lots[ticker] = Lot(
                    D(qty), paid, price - distance, price, i + HORIZONS[active.horizon], i
                )
                fills.append(
                    {
                        "date": d["date"],
                        "ticker": ticker,
                        "side": "BUY",
                        "qty": qty,
                        "price": str(price),
                        "stop": str(price - distance),
                    }
                )
        recovering = recovering + 1 if d.get("raw_bear") is False else 0
        nav = cash + exposure
        peak = max(peak, nav)
        mdd = min(mdd, nav / peak - 1)
        prev = nav
        fractions.append(float(cash / nav))
    wins = [x for x in returns if x > 0]
    losses = [x for x in returns if x < 0]

    def avg(values):
        return sum(values) / len(values) if values else None

    gain, loss = avg(wins), avg(losses)
    return {
        "id": s.name,
        "return_pct": float(prev / initial - 1),
        "mdd": float(mdd),
        "cash_pct": fractions[-1] if fractions else 1.0,
        "mean_cash": avg(fractions),
        "trades": len(returns),
        "positions": len(lots),
        "blocked": blocked,
        "stale": stale,
        "win_rate": len(wins) / len(returns) if returns else None,
        "avg_win": gain,
        "avg_loss": loss,
        "payoff": gain / -loss if gain and loss else None,
        "killed": killed,
        "fills": fills,
        "invested_return": float(pnl / invested) if invested else None,
        "realized": realized,
    }


def _stats(values, block):
    n = len(values)
    row = {"n": n, "mean": sum(values) / n if n else None, "ci_low": None, "ci_high": None}
    if n >= max(20, block * 2):
        means = shadow._block_bootstrap_means(np.asarray(values), block=block, n_boot=2000, seed=0)
        row.update(
            ci_low=float(np.percentile(means, 2.5)), ci_high=float(np.percentile(means, 97.5))
        )
    return row


def _pairs(days, market, horizon, chase):
    """독립 장부의 현금·슬롯 차이와 분리한 동일 날짜 1순위 고정 기간 비교."""
    hold = HORIZONS[horizon]
    selected, debate, abstain = [], [], []
    missing = pending = 0
    purchases = []
    fee = round_trip_bp(market) / 20000
    for i, d in enumerate(days[: max(0, len(days) - hold - 1)]):
        ranks = _rank(d, horizon)
        initial = _rank(d, horizon, "initial")
        if not ranks or not initial or not d[horizon] or d.get("blocked"):
            continue

        waiting = set()

        def outcome(t, i=i, d=d, waiting=waiting):
            prev = d["bars"].get(t)
            start = days[i + 1]["bars"].get(t)
            if (
                not tradable(prev)
                or not tradable(start)
                or not prev.get("atr")
                or any(b["change"] is None or b["change"] >= chase for b in (prev, start))
            ):
                return None
            factor = 1.0
            for k in range(i + 2, len(days)):
                bar = days[k]["bars"].get(t)
                if bar:
                    factor *= bar.get("adjustment", 1.0)
                if k >= i + hold + 1 and tradable(bar):
                    return bar["close"] * (1 - fee) / (factor * start["close"] * (1 + fee)) - 1
            waiting.add(t)
            return None

        a = outcome(ranks[0]["ticker"])
        b = outcome(d[horizon][0])
        c = outcome(initial[0]["ticker"])
        bought = next((r for r in ranks if r["action"] == "BUY"), None)
        if bought and b is not None:
            buy = outcome(bought["ticker"])
            if buy is not None:
                purchases.append(buy - b)
        if waiting:
            pending += 1
        elif None in (a, b, c):
            missing += 1
        if a is None:
            continue
        if b is not None:
            selected.append(a - b)
        if c is not None:
            debate.append(a - c)
        if all(r["action"] == "HOLD" for r in ranks):
            abstain.append(-a)
    return {
        "selection": _stats(selected, hold),
        "purchase": _stats(purchases, hold),
        "pending": pending,
        "debate": _stats(debate, hold),
        "abstention": {
            **_stats(abstain, hold),
            "avoided": sum(x for x in abstain if x > 0),
            "missed": -sum(x for x in abstain if x < 0),
        },
        "missing": missing,
    }


def compare(days, market, *, risk=None, quant_only=False):
    """시점순 기록으로 장부와 쌍 차이를 재현한다. 실계좌·주문·모델 접근 없음."""
    if any(a["date"] >= b["date"] for a, b in zip(days, days[1:], strict=False)):
        raise ValueError("거래일 중복 또는 역순")
    limits = dict(
        stop_pct=abs(D(str(getattr(risk, "stop_loss_pct", -0.15)))),
        trade_risk=D(str(getattr(risk, "risk_per_trade_pct", 0.02))),
        loss_stop=D(str(getattr(risk, "daily_loss_stop_pct", -0.05))),
        drawdown=D(str(getattr(risk, "killswitch_drawdown_pct", 0.15))),
        chase=getattr(risk, "chase_limit_pct", 0.1),
    )
    books, auto_books, controls, outcomes = [], [], [], {}
    for s in ([] if quant_only else BOOKS + AUTO_BOOKS) + CONTROLS:
        r = _book(days, s, market, 1, **limits)
        outcomes[s.name] = r.pop("realized")
        r["double_cost_return"] = _book(days, s, market, 2, **limits)["return_pct"]
        if s.horizon == "auto":
            auto_books.append(r)
        else:
            (controls if s.mode == "quant" else books).append(r)
    pairs = {}
    if not quant_only:
        for h in HORIZONS:
            pairs[h] = _pairs(days, market, h, limits["chase"])
            pairs[h]["market"] = {}
            for pct, mode in product((5, 10), ("pass", "force")):
                suffix = f"{pct}-{mode}"
                a, b = (outcomes[f"{h}-{k}-{suffix}"] for k in ("half", "flat"))
                by_entry = {}
                for key in sorted(a.keys() & b.keys()):
                    entry = key[0]
                    spread = days[entry - 1].get("breadth")
                    if spread is not None and spread >= 0.7:
                        by_entry[entry] = by_entry.get(entry, 0.0) + a[key] - b[key]
                stats = _stats(list(by_entry.values()), HORIZONS[h])
                stats["different_days"] = sum(x != 0 for x in by_entry.values())
                pairs[h]["market"][suffix] = stats
    return {
        "books": books,
        "auto_books": auto_books,
        "controls": controls,
        "pairs": pairs,
        "days": len(days),
        "cost_bp": round_trip_bp(market),
    }
