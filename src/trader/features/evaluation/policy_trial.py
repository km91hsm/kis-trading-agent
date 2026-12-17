"""전용 가상 세션. 장 전 한 번만 후보를 고정하고 중단된 단계만 다시 시도한다."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import numpy as np

from trader.features.accounts import api as accounts
from trader.features.evaluation import policy_ai
from trader.features.evaluation.policy_signal import COLUMNS, repair_window, signals
from trader.features.evaluation.policy_sim import compare
from trader.features.ml import api as ml
from trader.features.regime import api as regime
from trader.kernel.config import market_hours
from trader.kernel.config.time import MARKET_TZ
from trader.kernel.execution.costs import round_trip_bp
from trader.kernel.registry.types import JobSpec
from trader.kernel.session import agents, codex, run_store, runner

VERSION = "v1"
PHASES = ("initial", "critique", "final")
ALLOCATION = {
    "initial": "allocation_initial",
    "critique": "allocation_critique",
    "final": "allocation",
}


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def version(settings, market):
    """비용·위험 한도·모델·지침이 달라진 실험을 같은 장부에 섞지 않는다."""
    agent = agents.load_agent(policy_ai.AGENT)
    return (
        VERSION
        + "-"
        + codex.digest(
            [
                round_trip_bp(market),
                settings.risk.model_dump(mode="json"),
                settings.hedge.model_dump(mode="json"),
                policy_ai.PROMPT,
                agent.prompt,
                agents.model_for(policy_ai.AGENT.name, settings.models, agent.model),
                settings.llm.codex_debate.model,
                policy_ai.Ranking.model_json_schema(),
                policy_ai.Critique.model_json_schema(),
            ]
        )[:16]
    )


def _expected(conn, market, day, excluded):
    """편입 구간이 당일을 포함하는 전체 종목의 가격 수집 여부를 검사한다."""
    expected = {
        r[0]
        for r in conn.execute(
            "SELECT ticker FROM universe_members WHERE market=? AND first_seen<=? AND last_seen>=?",
            (market, day, day),
        )
    } - set(excluded)
    return expected


def complete(conn, market, frame, excluded):
    expected = _expected(conn, market, frame["date"], excluded)
    return bool(expected) and expected <= frame["bars"].keys()


def adjust(prior, revised, today, *, history=None):
    """정지 중에는 마지막 유효 종가를 보존하고 복귀한 첫 봉에만 수정 배율을 반영한다."""
    anchors = dict(prior.get("anchors", {}))
    for ticker, b in prior["bars"].items():
        anchors[ticker] = [prior["date"], b["close"]]
    for ticker, b in today["bars"].items():
        if ticker not in anchors:
            continue
        ref, old = anchors.pop(ticker)
        base = revised if ref == prior["date"] else (history or {}).get(ref)
        new = base["bars"].get(ticker) if base else None
        if new and old != new["close"]:
            b["adjustment"] = new["close"] / old
    if anchors:
        today["anchors"] = anchors


def _sessions(market, day, first, holiday, known):
    """장부를 이어갈 날짜와 신호에 필요한 직전 21거래일을 확인한다."""
    dates = []
    while len(dates) < 21 or day > first:
        if market_hours.has_session(market, day) and (day in known or not holiday(market, day)):
            dates.append(day)
        if (not dates and day < first - timedelta(days=30)) or day < first - timedelta(days=90):
            raise ValueError("시장 거래일 확인 실패")
        day -= timedelta(days=1)
    return sorted(dates)


def previous(market, now, holiday):
    day = now.astimezone(MARKET_TZ[market]).date() - timedelta(days=1)
    for _ in range(30):
        if market_hours.has_session(market, day) and not holiday(market, day):
            return day
        day -= timedelta(days=1)
    raise ValueError("직전 거래일 확인 실패")


def _load(conn, state, market, since, until, *, strict, excluded=(), forward=None):
    df = ml.load_all(
        state,
        market=market,
        since=since - timedelta(days=65) if since else None,
        until=until,
        columns=COLUMNS,
    )
    if forward is not None:
        expected = _expected(conn, market, str(until), excluded)
        calendar = _sessions(market, until, since, forward["holiday"], {v.date() for v in df.date})
        df, patches, absent = repair_window(
            df,
            market,
            until,
            expected,
            client_factory=forward["client_factory"],
            now=forward["now"],
            cache=forward["cache"],
            calendar=calendar,
        )
        if set(calendar) - {v.date() for v in df.date}:
            return df, [], None
    members, info = ml.pit_apply(df, conn, ml.PitCfg(strict=strict))
    eligible = members.loc[~members.ticker.isin(excluded)]
    days = signals(df, eligible)
    if forward is not None and days:
        days[-1].update(recovered=patches, missing_history=absent)
    for d in days:
        if market == "KR":
            for b in d["bars"].values():
                if b["change"] is not None and abs(b["change"]) >= 0.295:
                    b["locked"] = True
    return df, days, info["markets"].get(market, {}).get("recorded_since")


def history(conn, state, market, risk, *, since=None, until=None, excluded=()):
    """정량만 재생. 편입 기록 전후에 초기 자본과 포지션을 각각 재설정한다."""
    now = datetime.now(UTC)
    last = now.astimezone(MARKET_TZ[market]).date()
    if not market_hours.session_over(market, now):
        last -= timedelta(days=1)
    until = min(until or last, last)
    _, days, pit = _load(conn, state, market, since, until, strict=False, excluded=excluded)
    days = [
        d
        for d in days
        if (not since or d["date"] >= since.isoformat()) and d["date"] <= until.isoformat()
    ]

    def run(rows):
        result = compare(rows, market, risk=risk, quant_only=True)
        for book in result["controls"]:
            book.pop("fills")
        return result | {
            "no_liquidity_sample": sum(d["liquid_count"] == 0 for d in rows),
            "first": rows[0]["date"] if rows else None,
            "last": rows[-1]["date"] if rows else None,
        }

    return {
        "market": market,
        "pit_since": pit,
        "version": VERSION,
        "exploratory": run([d for d in days if not pit or d["date"] < pit]),
        "pit": run([d for d in days if pit and d["date"] >= pit]),
    }


def legacy(conn, settings, state, market, frame, history_days=()):
    """구 비교군에만 저장된 스캔 및 시장 판정을 결합한다."""
    day = date.fromisoformat(frame["date"])
    root = run_store.market_dir(day, market, state)
    frame.update(legacy=[], raw_bear=None, regime=None, tilt_up=False)
    try:
        data = run_store.read_checkpoint(root, "_market_inputs") or {}
        data = data.get("data", data)
        info = data.get("regime") or {}
        cfg = settings.hedge
        count = info.get("count")
        if (
            count is None
            or info.get("refresh_error")
            or (info.get("asof") and info["asof"][:10] != frame["date"])
        ):
            return
        frame.update(regime=info["state"], raw_bear=count >= cfg.bear_min_signals)
        view = regime.view_today(conn, market, day) or {}
        frame["tilt_up"] = bool(
            cfg.agent_gate
            and view.get("stance") == "RISK_ON"
            and (view.get("confidence") or 0) >= cfg.agent_min_confidence
        )
        prices = {}
        cutoff = frame["date"]
        if data.get("asof"):
            asof = datetime.fromisoformat(data["asof"])
            if not market_hours.session_over(market, asof):
                cutoff = min(
                    cutoff, str(asof.astimezone(MARKET_TZ[market]).date() - timedelta(days=1))
                )
        for r in data["index"]["closes"]:
            if r["date"] <= cutoff and float(r["close"]) > 0:
                prices[r["date"]] = float(r["close"])
        dates = sorted(prices)
        if len(dates) < 11:
            return
        reference = (
            frame
            if dates[-1] == frame["date"]
            else next((r for r in history_days if r["date"] == dates[-1]), None)
        )
        if reference is None:
            return
        threshold = max(0, prices[dates[-1]] / prices[dates[-11]] - 1)
        scan = run_store.read_checkpoint(root, "_scan") or {}
        scored = {
            r["ticker"]: float(r["score"])
            for r in scan.get("data", scan)["candidates"]
            if r.get("score") is not None
            and (reference["bars"].get(r["ticker"], {}).get("ret10") or 0) > threshold
        }
        frame["legacy"] = sorted(scored, key=scored.get, reverse=True)[:2]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        frame["legacy"] = []


def _publish(conn, market, risk, stamp, v):
    days, recent = [], []
    for day, status, raw, recorded in conn.execute(
        "SELECT day,status,frame,stages FROM policy_days WHERE market=? AND version=? ORDER BY day",
        (market, v),
    ):
        frame, stages = json.loads(raw), json.loads(recorded)
        if status == "ok":
            frame["allocation"] = stages.get("allocation")
            for phase in ("initial", "final"):
                frame[phase] = stages.get(phase, [])
        days.append(frame)
        recent.append(
            {
                "date": day,
                "status": status,
                "breadth": frame.get("breadth"),
                "recovered_bars": len(frame.get("recovered", [])),
                "missing_history": len(frame.get("missing_history", [])),
                "timings": stages.get("timings", {}),
                "failure": stages.get("failure"),
                **{k: stages.get(k) for k in ALLOCATION.values()},
                **{phase: stages.get(phase, []) for phase in PHASES},
            }
        )
    result = compare(days, market, risk=risk)
    for b in result["books"] + result["controls"] + result.get("auto_books", []):
        b["fills"] = b["fills"][-20:]
    result.update(recent=recent[:-6:-1], version=v, updated_at=stamp)
    encoded = _json(result)
    with conn:
        conn.execute(
            "INSERT INTO policy_reports VALUES(?,?,?,?) ON CONFLICT(market,version) DO UPDATE "
            "SET updated_at=excluded.updated_at,summary=excluded.summary "
            "WHERE policy_reports.updated_at<=excluded.updated_at",
            (market, v, stamp, encoded),
        )


def report(conn, market, v=None):
    row = conn.execute(
        "SELECT summary FROM policy_reports WHERE market=? "
        "AND (? IS NULL OR version=?) ORDER BY updated_at DESC LIMIT 1",
        (market, v, v),
    ).fetchone()
    return json.loads(row[0]) if row else {**compare([], market), "recent": [], "version": VERSION}


def _preopen(market, now):
    local = now.astimezone(MARKET_TZ[market])
    return local.strftime("%H:%M") < market_hours.REGULAR[market][0]


def record(conn, settings, market, frame, df, *, state, now, ask):
    """선점과 각 응답만 짧게 커밋한다. 모델 호출 중에는 쓰기 잠금을 잡지 않는다."""
    v = version(settings, market)
    key = (market, v, frame["date"])
    start = now().astimezone(UTC)
    where = "WHERE market=? AND version=? AND day=?"
    current = conn.execute("SELECT status,updated_at FROM policy_days " + where, key).fetchone()
    if current and current[0] == "ok":
        report_stamp = conn.execute(
            "SELECT updated_at FROM policy_reports WHERE market=? AND version=?", (market, v)
        ).fetchone()
        if not report_stamp or report_stamp[0] < current[1]:
            _publish(conn, market, settings.risk, current[1], v)
        return {"skipped": "기록 완료"}
    if not current:
        payload = policy_ai.payload(
            conn, state, market, start, frame, df, settings.risk.stop_loss_pct
        )
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status,updated_at,inputs,stages FROM policy_days " + where, key
        ).fetchone()
        if row:
            status, stamp, raw, stored = row
            if status in ("ok", "prices"):
                return {"skipped": "기록 완료"}
            if status == "running" and start - datetime.fromisoformat(stamp) < timedelta(
                minutes=35
            ):
                return {"skipped": "분석 진행 중"}
            payload, stages = json.loads(raw), json.loads(stored)
            if stages["attempt"] >= 2:
                return {"error": "재시도 한도 도달"}
        else:
            stages = {"attempt": 0, "timings": {}, "events": []}
            conn.execute(
                "INSERT INTO policy_days VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    *key,
                    start.isoformat(),
                    start.isoformat(),
                    "running",
                    _json(frame),
                    _json(payload),
                    "{}",
                ),
            )
        stages["attempt"] += 1
        stages.pop("failure", None)
        conn.execute(
            "UPDATE policy_days SET status='running',updated_at=?,stages=? " + where,
            (start.isoformat(), _json(stages), *key),
        )

    def save(status):
        stamp = now().astimezone(UTC).isoformat()
        with conn:
            changed = conn.execute(
                "UPDATE policy_days SET status=?,updated_at=?,stages=? "
                + where
                + " AND status='running' AND json_extract(stages,'$.attempt')=?",
                (status, stamp, _json(stages), *key, stages["attempt"]),
            )
            if changed.rowcount != 1:
                raise RuntimeError("분석 선점 만료")
            if status != "running" and (accounts.is_paused(conn) or regime.killswitch_reason(conn)):
                conn.execute(
                    "UPDATE policy_days SET frame=json_set(frame,'$.blocked',1) " + where, key
                )
        if status != "running":
            _publish(conn, market, settings.risk, stamp, v)

    for phase in PHASES:
        if not payload["candidates"] or phase in stages:
            continue
        inputs = {
            **payload,
            "phase": phase,
            **{p: stages[p] for p in (*PHASES, *ALLOCATION.values()) if p in stages},
        }
        then = time.monotonic()
        try:
            if not _preopen(market, now()):
                raise TimeoutError("장 시작")
            raw = ask(phase, inputs)
            answer = policy_ai.validate(phase, inputs, raw)
            if (
                not _preopen(market, now())
                or now().astimezone(MARKET_TZ[market]).date()
                != start.astimezone(MARKET_TZ[market]).date()
            ):
                raise TimeoutError("장 시작")
            stages[ALLOCATION[phase]] = raw[
                "allocation_critique" if phase == "critique" else "allocation"
            ]
            stages[phase] = answer
        except Exception as exc:
            stages["failure"] = phase + " / " + type(exc).__name__
        duration = round(time.monotonic() - then, 3)
        stages["timings"][phase] = duration
        stages["events"].append([phase, duration, phase not in stages])
        if phase not in stages:
            save("error")
            return {"error": stages["failure"]}
        save("running")
    save("ok")
    return {"status": "ok", "day": key[-1], "candidates": len(payload["candidates"])}


def telemetry(conn, market, now):
    """최근 30일의 완료·실패만 단계별로 집계한다."""
    since = (now.astimezone(UTC) - timedelta(days=30)).isoformat()
    samples = defaultdict(list)
    for kind, status, elapsed in conn.execute(
        "SELECT kind,status,(julianday(finished_at)-julianday(started_at))*86400 FROM runs "
        "WHERE market=? AND started_at>=? AND status IN ('ok','error')",
        (market, since),
    ):
        samples[kind].append((elapsed, status == "error"))
    for role, status, elapsed in conn.execute(
        "SELECT agent,status,duration_ms/1000.0 FROM agent_calls WHERE market=? AND created_at>=? "
        "AND agent<>'policy_ranker' AND status IN ('ok','error')",
        (market, since),
    ):
        samples["AI · " + role].append((elapsed, status == "error"))
    for row in conn.execute(
        "SELECT stages FROM policy_days WHERE market=? AND created_at>=?",
        (market, since),
    ):
        for phase, seconds, failed in json.loads(row[0]).get("events", []):
            samples[phase].append((seconds, failed))
    result = []
    for stage, values in sorted(samples.items()):
        times = [s for s, _ in values if s is not None and s >= 0]
        result.append(
            {
                "stage": stage,
                "count": len(values),
                "failure_rate": sum(f for _, f in values) / len(values),
                "p50_s": round(float(np.median(times)), 2) if times else None,
                "p95_s": round(float(np.percentile(times, 95)), 2) if times else None,
            }
        )
    return result


def body(deps, job):
    settings, market = deps.settings, job.market
    now = deps.now()
    if not settings.policy_trial.enabled or runner.is_fake() or not _preopen(market, now):
        return {"skipped": "비활성·테스트 또는 장 시작 후"}
    holiday = deps.ports["accounts"].holiday_fn()
    day = previous(market, now, holiday)
    v = version(settings, market)
    excluded = regime.excluded_tickers(settings, market)
    with closing(deps.conn_factory()) as conn:
        row = conn.execute(
            "SELECT day,frame FROM policy_days WHERE market=? AND version=? "
            "ORDER BY day DESC LIMIT 1",
            (market, v),
        ).fetchone()
        last = row[0] if row else None
        if last and last > str(day):
            return {"error": "거래일 역전"}

        def ask(phase, inputs):
            if deps.stop_event.is_set():
                raise InterruptedError("실행 중단")
            return policy_ai.ask(
                conn, settings, phase, inputs, cancel=deps.stop_event, now=deps.now
            )

        previous_frame = json.loads(row[1]) if row else {}
        if last == str(day):
            return record(
                conn,
                settings,
                market,
                previous_frame,
                None,
                state=deps.state,
                now=deps.now,
                ask=ask,
            )
        since = date.fromisoformat(last) if last else day
        df, days, pit = _load(
            conn,
            deps.state,
            market,
            since,
            day,
            strict=True,
            excluded=excluded,
            forward=dict(
                now=now,
                holiday=holiday,
                cache=previous_frame.get("recovered", []),
                client_factory=lambda: deps.ports["accounts"].market_client(),
            ),
        )
        if (
            not days
            or days[-1]["date"] != str(day)
            or not pit
            or not complete(conn, market, days[-1], excluded)
        ):
            return {"error": "직전 거래일 완성 일봉 또는 유니버스 미확인"}
        if not days[-1]["liquid_count"] and days[-1]["missing_history"]:
            return {"error": "유동성 비교용 21거래일 일봉 부족"}
        if last and last < str(day):
            revised = next((r for r in days if r["date"] == last), None)
            if revised is None:
                return {"error": "직전 기록 수정주가 확인 실패"}
            history = {r["date"]: r for r in days}
            previous_day = previous_frame
            for current in days:
                if current["date"] > last:
                    adjust(previous_day, history[previous_day["date"]], current, history=history)
                    previous_day = current
        with conn:
            for d in days[:-1]:
                if last and last < d["date"]:
                    stamp = now.astimezone(UTC).isoformat()
                    d.update(short=[], mid=[], legacy=[], blocked=True)
                    conn.execute(
                        "INSERT OR IGNORE INTO policy_days VALUES(?,?,?,?,?,?,?,?,?)",
                        (market, v, d["date"], stamp, stamp, "prices", _json(d), "{}", "{}"),
                    )
        frame = days[-1]
        legacy(conn, settings, deps.state, market, frame, days)
        frame["blocked"] = bool(accounts.is_paused(conn) or regime.killswitch_reason(conn))

        return record(conn, settings, market, frame, df, state=deps.state, now=deps.now, ask=ask)


JOB = JobSpec(
    id="{market}_policy_trial",
    kind="policy_trial",
    trigger="cron",
    per_market=True,
    schedule_key="policy_trial.{market}",
    interval_s=None,
    enabled=lambda s: s.policy_trial.enabled,
    gate="session",
    heavy=True,
    misfire="default",
    catch_up="none",
    start_soon_s=0,
    body=body,
    days="mon-fri",
)
