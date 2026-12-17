"""장전에 고정한 가격과 AI 판단을 현물 레인에 읽기 전용으로 제공한다."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

from trader.features.evaluation import policy_ai, policy_sim, policy_trial
from trader.features.evaluation.policy_signal import HORIZONS
from trader.features.ingest import api as ingest
from trader.kernel.config import market_hours
from trader.kernel.config.time import MARKET_TZ


def _snapshot(conn, settings, market, now, holiday_fn):
    """같은 시장 현지일 장전에 생성한 현재 버전의 직전 거래일만 읽는다."""
    if now.tzinfo is None or market not in MARKET_TZ:
        return None

    def holiday(market, day):
        result = holiday_fn(market, day)
        if not isinstance(result, bool):
            raise ValueError("휴장일 미확인")
        return result

    today = now.astimezone(MARKET_TZ[market]).date()
    if not market_hours.has_session(market, today) or holiday(market, today):
        return None
    day = policy_trial.previous(market, now, holiday).isoformat()
    row = conn.execute(
        "SELECT created_at,updated_at,status,frame,inputs,stages FROM policy_days "
        "WHERE market=? AND version=? AND day=?",
        (market, policy_trial.version(settings, market), day),
    ).fetchone()
    if not row:
        return None
    created = datetime.fromisoformat(row["created_at"])
    frame = json.loads(row["frame"])
    if (
        created.tzinfo is None
        or created > now
        or created.astimezone(MARKET_TZ[market]).date() != today
        or not policy_trial._preopen(market, created)
        or frame["date"] != day
    ):
        return None
    return row, frame, created


def _final(row, frame, market, created):
    """입력 후보·가격을 대조한 뒤 최초 판단과 반론까지 모두 다시 검증한다."""
    inputs, stages = json.loads(row["inputs"]), json.loads(row["stages"])
    expected = [(h, t) for h in HORIZONS for t in frame[h]]
    candidates = inputs["candidates"]
    if (
        inputs["market"] != market
        or inputs["day"] != frame["date"]
        or datetime.fromisoformat(inputs["asof"]) != created
        or "failure" in stages
        or not expected
        or not isinstance(frame["missing_history"], list)
        or len(candidates) != len(expected)
        or len(set(expected)) != len(expected)
        or {(c["horizon"], c["ticker"]) for c in candidates} != set(expected)
    ):
        return None
    for c in candidates:
        sources = c["sources"]
        bar = frame["bars"][c["ticker"]]
        prices = sources["price"]
        if (
            len(prices) != 21
            or any(not _number(p) or p <= 0 or not _number(v) or v < 0 for p, v in prices)
            or prices[-1][0] != bar["close"]
            or sources["atr"] != bar["atr"]
        ):
            return None
    for phase in policy_trial.PHASES:
        key = policy_trial.ALLOCATION[phase]
        field = "allocation_critique" if phase == "critique" else "allocation"
        data = {"rows": stages[phase], field: stages[key]}
        inputs["phase"] = phase
        inputs[phase] = policy_ai.validate(phase, inputs, data)
        inputs[key] = stages[key]
    return inputs["final"], inputs["allocation"]


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _tradable(bar):
    return bar["tradable"] is True and _number(bar["close"]) and policy_sim.tradable(bar)


def strategy_signal(conn, settings, market, now, variant, holiday_fn):
    """정상 관망은 빈 picks, 자료 부족·실패·차단은 None. 당일 호가·계좌 위험은 레인이 검사한다."""
    choice = policy_sim.CHOICES.get(variant)
    if not choice or not settings.policy_trial.enabled:
        return None
    snapshot = _snapshot(conn, settings, market, now, holiday_fn)
    if not snapshot:
        return None
    row, frame, created = snapshot
    updated = datetime.fromisoformat(row["updated_at"])
    if (
        row["status"] != "ok"
        or frame["blocked"] is not False
        or not created <= updated <= now
        or not policy_trial._preopen(market, updated)
    ):
        return None
    result = _final(row, frame, market, created)
    if not result:
        return None
    final, allocation = result
    s = policy_sim.strategy_for(choice, allocation)
    if not s:
        return None
    weight = policy_sim.entry_weight(s, frame.get("breadth"))
    if not weight:
        return None
    frame["final"] = final

    ranked = {p["ticker"]: p for p in final if p["horizon"] == s.horizon}
    exchanges = (
        {item.symbol: item.exchange for item in ingest.load_universe().us} if market == "US" else {}
    )
    picks = []
    for ticker in policy_sim._picks(s, frame, recovering=0):
        bar, pick = frame["bars"][ticker], ranked[ticker]
        if (
            ticker in frame["missing_history"]
            or not _tradable(bar)
            or not _number(bar["atr"])
            or bar["atr"] <= 0
            or not _number(bar["change"])
            or bar["change"] >= settings.risk.chase_limit_pct
        ):
            continue
        picks.append(
            {
                "ticker": ticker,
                **({"exchange": exchanges[ticker]} if ticker in exchanges else {}),
                "close": float(bar["close"]),
                "atr": float(bar["atr"]),
                "target": pick["target"],
                "reason": pick["reason"],
                "forced": pick["action"] == "HOLD",
            }
        )
    return {
        "day": frame["date"],
        "created_at": created.astimezone(UTC).isoformat(),
        "variant": s.name,
        "allocation_reason": allocation["reason"].strip() if choice.horizon == "auto" else "",
        "hold": HORIZONS[s.horizon],
        "weight": float(weight),
        "cap": 2 * s.pct / 100,
        "picks": picks,
    }


def strategy_bar(conn, settings, market, now, ticker, holiday_fn, latest_row=None):
    """장전 선점 때 저장된 종가는 신규 매수 차단·AI 실패 시에도 보유 판단에 쓴다."""
    snapshot = _snapshot(conn, settings, market, now, holiday_fn)
    if snapshot:
        _, frame, _ = snapshot
        bar = frame["bars"].get(ticker)
        if bar:
            if _tradable(bar):
                return {"day": frame["date"], "close": float(bar["close"])}
            # 확인된 거래정지·체결 불가 상태를 단순 종가로 덮어쓰지 않는다.
            if bar.get("halted") or bar.get("locked") or bar.get("tradable") is False:
                return None
    # 평가 중지, 장전 작업 누락, 유니버스에서 빠진 보유 종목도 보호한다.
    if not latest_row:
        return None
    day = policy_trial.previous(market, now, holiday_fn)
    row = latest_row(ticker, market, day)
    if not row or row.get("date") != day.isoformat():
        return None
    close, volume = float(row["close"]), float(row["volume"])
    if not (0 < close < math.inf and 0 < volume < math.inf):
        return None
    return {"day": day.isoformat(), "close": close}
