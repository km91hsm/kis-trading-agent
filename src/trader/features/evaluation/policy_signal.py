"""당시 투자 대상의 완성 일봉만 사용한다. AI 순위와 별도로 정량 순위를 보존한다."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

HORIZONS = {"short": 5, "mid": 20}
FACTS = (
    "roe",
    "op_margin",
    "debt_ratio",
    "flow_foreign_20d",
    "flow_inst_20d",
    "op_margin_vs_sector",
    "roe_vs_sector",
    "news_count",
)
COLUMNS = ("close", "volume", "atr_14", *FACTS)


def signals(df: pd.DataFrame, eligible: pd.DataFrame) -> list[dict]:
    """편입 전 봉으로도 지표를 계산하고 청산용 시세는 편출 뒤에도 유지한다."""
    if df.empty:
        return []
    px = df.pivot(index="date", columns="ticker", values="close").astype(float)
    vol = df.pivot(index="date", columns="ticker", values="volume").astype(float)
    px = px.where(np.isfinite(px) & (px > 0))
    value = (px * vol).where(np.isfinite(vol) & (vol > 0))
    universe = (
        eligible.assign(member=True)
        .pivot(index="date", columns="ticker", values="member")
        .reindex_like(px)
        .eq(True)
    )
    atr = df.pivot(index="date", columns="ticker", values="atr_14").astype(float)
    avg = value.rolling(20).mean().where(universe)
    ratio = value / value.shift().rolling(20).median()
    liquid = avg.ge(avg.quantile(0.30, axis=1), axis=0) & atr.gt(0) & np.isfinite(atr)
    breakout = px.gt(px.shift().rolling(5).max()) & ratio.gt(1)
    short = ratio.where(liquid & breakout)
    momentum = px / px.shift(20) - 1
    mid = momentum.where(liquid & momentum.gt(0))
    valid = universe & px.notna() & px.shift(5).notna()
    breadth = (valid & px.lt(px.shift(5))).sum(axis=1) / valid.sum(axis=1).replace(0, np.nan)
    changes = px / px.shift() - 1
    ret10 = px / px.shift(10) - 1
    out = []
    for i, day in enumerate(px.index):
        bars = {}
        for t, p, v, a, change, r in zip(
            px.columns,
            px.values[i],
            vol.values[i],
            atr.values[i],
            changes.values[i],
            ret10.values[i],
            strict=True,
        ):
            if not np.isfinite(p):
                continue
            bars[t] = {
                "close": float(p),
                "tradable": bool(np.isfinite(v) and v > 0),
                "change": float(change) if np.isfinite(change) else None,
                "atr": float(a) if np.isfinite(a) and a > 0 else None,
                "ret10": float(r) if np.isfinite(r) else None,
            }

        def top(table, i=i):
            return (
                table.iloc[i]
                .dropna()
                .sort_values(ascending=False, kind="stable")
                .index[:5]
                .tolist()
            )

        out.append(
            {
                "date": day.date().isoformat(),
                "short": top(short),
                "mid": top(mid),
                "liquid_count": int(liquid.iloc[i].sum()),
                "bars": bars,
                "breadth": float(breadth.iloc[i]) if pd.notna(breadth.iloc[i]) else None,
            }
        )
    return out


def repair_window(df, market, day, tickers, client_factory, *, now, cache, calendar=None):
    """전진 평가에서만 최근 21일 빈칸을 보완한다. 원본 피처와 확정된 입력은 바꾸지 않는다."""
    from trader.features.ingest import api as ingest
    from trader.kernel.config.market_hours import completed_candles

    # 당일 데이터 자체가 없으면 장 전 평가를 보류한다.
    window = (calendar or sorted({v.date() for v in df.date if v.date() <= day}))[-21:]
    if not window or window[-1] != day or len(window) < 21:
        return df, [], sorted(tickers)
    prices = {
        (r.ticker, r.date.date()): float(r.close)
        for r in df.loc[df.date >= pd.Timestamp(window[0])].itertuples()
        if pd.notna(r.close) and pd.notna(r.volume) and r.close > 0
    }
    gaps = {t: set(window) - {d for d in window if (t, d) in prices} for t in tickers}
    extra = []

    def fill(t, d, p, v, atr):
        if d not in gaps[t] or p <= 0 or v < 0:
            return
        gaps[t].remove(d)
        extra.append(dict(market=market, ticker=t, date=str(d), close=p, volume=v, atr_14=atr))

    for r in cache:
        t = r["ticker"]
        if (
            t in gaps
            and r["anchor_close"] is not None
            and prices.get((t, date.fromisoformat(r["anchor"]))) == r["anchor_close"]
        ):
            fill(t, date.fromisoformat(r["date"]), r["close"], r["volume"], r["atr_14"])
    if any(gaps.values()) and (client := client_factory()) is not None:
        exchanges = (
            {r.symbol: r.exchange for r in ingest.load_universe().us} if market == "US" else {}
        )
        for t, missing in sorted(gaps.items()):
            if not missing or (market == "US" and t not in exchanges):
                continue
            try:
                raw = (
                    client.get_daily_kr(t, days=42)
                    if market == "KR"
                    else client.get_daily_us(t, exchanges[t], days=42)
                )
                bars = completed_candles(market, [r for r in raw if r.date <= day], now)
                if not bars or bars[-1].date != day:
                    continue
                # 수정주가 기준이 다르면 과거 종가를 현재 봉에 이어 붙이지 않는다.
                if any(
                    prices.get((t, b.date), float(b.close)) != float(b.close)
                    for b in bars
                    if b.date in window
                ):
                    continue
                data = ingest.indicators.indicator_frame(ingest.indicators.to_frame(bars))
                for b in bars:
                    if b.date in missing:
                        atr = data.at[b.date, "atr_14"]
                        fill(
                            t,
                            b.date,
                            float(b.close),
                            int(b.volume),
                            float(atr) if pd.notna(atr) else None,
                        )
            except Exception:
                # 일부 종목 조회 실패 시 다른 종목의 평가를 계속한다.
                continue
    absent = sorted(t for t, missing in gaps.items() if missing)
    if not extra:
        return df, [], absent
    patch = pd.DataFrame(extra)
    patch["date"] = pd.to_datetime(patch.date)
    # 결측으로 남은 원래 행만 대체한다. 임의로 거래량을 채우지 않는다.
    keys = ["date", "ticker"]
    original = df.set_index(keys)
    patch = patch.set_index(keys)
    merged = original.combine_first(patch).reset_index()
    for r in extra:
        t = r["ticker"]
        anchor = next((d for d in reversed(window) if (t, d) in prices), day)
        r.update(anchor=str(anchor), anchor_close=prices.get((t, anchor)))
    return merged, extra, absent
