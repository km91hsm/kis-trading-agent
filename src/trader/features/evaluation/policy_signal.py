"""당시 투자 대상의 완성 일봉만 사용한다. AI 순위와 별도로 정량 순위를 보존한다."""

from __future__ import annotations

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
                "bars": bars,
                "breadth": float(breadth.iloc[i]) if pd.notna(breadth.iloc[i]) else None,
            }
        )
    return out
