import { useState } from "react";
import { Chip } from "../../components/Chip";
import { Stats } from "../../components/Stats";
import { Table, type Column } from "../../components/Table";
import { fmtPct } from "../../lib/format";
import { strategyName } from "../../lib/spot-strategy";

type Num = number | null;
type Horizon = "short" | "mid";
type Tab = Horizon | "legacy";
type Stat = { n: number; mean: Num; ci_low: Num; ci_high: Num };
type Pair = {
  selection: Stat; purchase?: Stat; pending?: number; debate: Stat; abstention: Stat & { avoided: number; missed: number };
  missing: number; market: Record<string, Stat & { different_days: number }>;
};
type Fill = { date: string; ticker: string; side: string; qty: number; price: string; reason?: string };
type Book = {
  id: string; trades: number; positions: number; cash_pct: number; mean_cash: Num; return_pct: number;
  win_rate: Num; mdd: number; avg_win: Num; avg_loss: Num; payoff: Num; invested_return: Num;
  double_cost_return: number; stale: number; blocked: number; killed: boolean; fills: Fill[];
};
type Candidate = { ticker: string; horizon: Horizon; evidence: string[] };
type Pick = Candidate & {
  rank: number; action: "BUY" | "HOLD"; reason: string; risk: string; catalyst: string;
  holding_days: number; target: Num; invalidation: string; response: string; gaps: string[];
};
type Allocation = { variant: string; reason: string; rebuttal: string };
type Day = {
  allocation?: Allocation | null; allocation_initial?: Allocation | null; allocation_critique?: string | null;
  date: string; status: string; failure: string | null; breadth: Num; missing_history: number; recovered_bars: number;
  initial: Pick[]; final: Pick[]; critique: (Candidate & { objection: string })[];
};
type Stage = { stage: string; count: number; p50_s: Num; p95_s: Num; failure_rate: number };
export type Trial = {
  enabled: boolean; days: number; cost_bp: number; recent: Day[]; stages: Stage[];
  books: Book[]; auto_books?: Book[]; controls: Book[]; pairs: Record<Horizon, Pair>;
};

const labels = { short: "단기", mid: "중기", legacy: "기존 6안" };
const stages: Record<string, string> = {
  initial: "Claude 초기 평가", critique: "Codex 반론", final: "Claude 최종 평가",
  policy_trial: "가상 매매정책", analyze: "종목 분석", scan_analyze: "후보 분석", market: "시장 분석",
};
const action = (p: Pick) => p.action === "BUY" ? "매수" : "관망";

function variant(id: string) {
  const [, risk, pct] = id.split("-");
  if (risk === "quant") return "정량 1순위 · " + pct + "%";
  if (!risk) {
    const name = { A: "기존 국면", B: "상대 강도", C: "이틀 회복" }[id[0]];
    return id + " · " + name + (id.endsWith("1") ? " 5%" : " 10%");
  }
  return strategyName(id);
}

function Books({ rows }: { rows: Book[] }) {
  const columns: Column<Book>[] = [
    { key: "id", label: "정책 · 종목 한도", width: "31%", long: true, render: b => variant(b.id) },
    { key: "return", label: "누적 순수익", width: "13%", align: "num", render: b => fmtPct(b.return_pct) },
    { key: "mdd", label: "최대낙폭", width: "12%", align: "num", render: b => fmtPct(b.mdd) },
    { key: "cost", label: "비용 2배", width: "12%", align: "num", render: b => fmtPct(b.double_cost_return) },
    { key: "cash", label: "평균 현금", width: "12%", align: "num", render: b => fmtPct(b.mean_cash) },
    { key: "win", label: "승률", width: "11%", align: "num", render: b => fmtPct(b.win_rate) },
    { key: "trades", label: "청산", width: "9%", align: "num", render: b => b.trades },
  ];
  return <Table columns={columns} rows={rows} rowKey={b => b.id} expand={b => <>
    {b.killed && <Chip tone="warn">손실 한도 도달</Chip>}
    <Stats cols={4} items={[
      { label: "평균 이익", value: fmtPct(b.avg_win) }, { label: "평균 손실", value: fmtPct(b.avg_loss) },
      { label: "손익비", value: b.payoff?.toFixed(2) ?? "—" },
      { label: "청산 투자금 대비", value: fmtPct(b.invested_return) },
      { label: "보유 종목", value: b.positions }, { label: "현재 현금", value: fmtPct(b.cash_pct) },
      { label: "진입 제외", value: b.blocked }, { label: "가격 갱신 보류", value: b.stale },
    ]} />
    {b.fills.slice().reverse().map(f => <p key={f.date + f.ticker + f.side}>
      {f.date} · {f.ticker} · {f.side === "BUY" ? "편입" : f.reason === "stop" ? "손절" : "만기"} · {f.qty}주 × {f.price}
    </p>)}
  </>} />;
}

function Effects({ data, horizon }: { data: Pair; horizon: Horizon }) {
  const { selection, debate, abstention, market } = data;
  type Row = Stat & { label: string };
  const rows = [
    { label: "최종 1위 − 정량 1위", ...selection },
    ...(data.purchase ? [{ label: "매수 최상위 − 정량 1위", ...data.purchase }] : []),
    { label: "최종 1위 − 초기 1위", ...debate },
    { label: "전원 관망 − 최종 1위", ...abstention },
  ];
  const columns: Column<Row>[] = [
    { key: "label", label: "비교", width: "37%", long: true, render: r => r.label },
    { key: "n", label: "표본", width: "12%", align: "num", render: r => r.n },
    { key: "mean", label: "평균차", width: "18%", align: "num", render: r => fmtPct(r.mean) },
    { key: "ci", label: "95% 신뢰구간", width: "33%", align: "num",
      render: r => r.ci_low == null ? "표본 부족" : fmtPct(r.ci_low) + " ~ " + fmtPct(r.ci_high) },
  ];
  return <>
    <h3 className="perf-sub">AI 판단 평가</h3>
    <p className="perf-note">고정 만기 수익률을 같은 날끼리 비교합니다. {horizon === "short" ? 20 : 40}쌍부터 보유 기간 중복을 반영한 구간을 표시합니다. 가격 등 누락 {data.missing}건 · 청산 대기 {data.pending ?? 0}건</p>
    <Table columns={columns} rows={rows} rowKey={r => r.label} />
    {abstention.n > 0 && <p>전원 관망 {abstention.n}회 합계 · 피한 손실 {fmtPct(abstention.avoided)} · 놓친 수익 {fmtPct(abstention.missed)}</p>}
    <details className="performance-details">
      <summary>위험 시 절반 편입의 효과</summary>
      <p className="perf-note">위험 신호 다음 날 두 정책이 같이 편입해 청산한 거래만 비교합니다. 진입일별 초기 자본 대비 순손익 차이입니다.</p>
      <Table columns={columns} rowKey={r => r.label} rows={Object.entries(market).map(([key, v]) =>
        ({ ...v, label: key.split("-")[0] + "% · " + (key.endsWith("pass") ? "관망 허용" : "조건부 편입") + " · 차이 발생 " + v.different_days + "일" }))} />
    </details>
  </>;
}

function AllocationReview({ recent, day, onDate }: { recent: Day[]; day?: Day; onDate(date: string): void }) {
  if (!day) return null;
  const allocation = day.status === "ok" ? day.allocation : null;
  return <div className="trial-reasons">
    <div className="trial-bar">
      <h3 className="perf-sub">장전 AI 전략 선택</h3>
      <select aria-label="판단일" value={day.date} onChange={e => onDate(e.target.value)}>
        {recent.map(d => <option key={d.date}>{d.date}</option>)}
      </select>
    </div>
    <p className="perf-note">최근 5거래일 하락 종목 비율 {fmtPct(day.breadth)}
      {day.recovered_bars > 0 && <> · 일봉 {day.recovered_bars}건 보완</>}
      {day.missing_history > 0 && <> · 이력 부족 {day.missing_history}종목</>}</p>
    {day.status === "error" ? <p role="status">분석 실패 · {day.failure} · AI 편입 제외</p>
      : day.status === "prices" ? <p>가격만 반영한 날입니다.</p> : null}
    {allocation ? <>
      <p><strong>{strategyName(allocation.variant)}</strong></p>
      <p>선택 근거 · {allocation.reason}</p>
      {day.allocation_initial && <p>초기 전략 · {strategyName(day.allocation_initial.variant)} · {day.allocation_initial.reason}</p>}
      {day.allocation_critique && <p>반론 · {day.allocation_critique}</p>}
      <p>반론 검토 · {allocation.rebuttal}</p>
    </> : <p>유효한 전략 선택이 없어 AI 자동 정책은 신규 매수를 건너뜁니다.</p>}
  </div>;
}

function Reasons({ day, horizon }: { day?: Day; horizon: Horizon }) {
  if (!day) return null;
  const rows = day.final.filter(r => r.horizon === horizon);
  return <div className="trial-reasons">
    <h3 className="perf-sub">종목별 판단 근거 · {day.date}</h3>
    {!rows.length && <p>이 기간의 최종 판단이 없습니다.</p>}
    {rows.map(r => {
      const same = (other: Candidate) => other.ticker === r.ticker && other.horizon === horizon;
      const first = day.initial.find(same);
      const critique = day.critique.find(same);
      return <details key={r.ticker} className="performance-details">
        <summary>{r.rank}위 · {r.ticker} · {action(r)} <small>{r.reason}</small></summary>
        <p>Claude 초기 판단 · {first && first.rank + "위 " + action(first) + " · " + first.reason}</p>
        <p>Codex 반론 · {critique?.objection}</p>
        <p>Claude 최종 판단 · {r.response}</p>
        <p>상승 촉매 · {r.catalyst}</p><p>하락 위험 · {r.risk}</p>
        <p>목표가 {r.target ?? "—"} · 예상 보유 {r.holding_days}거래일 · 무효화 조건 {r.invalidation}</p>
        <p>근거 자료 · {r.evidence.join(", ")}<br />부족한 자료 · {r.gaps.join(", ") || "없음"}</p>
      </details>;
    })}
  </div>;
}

function Timing({ rows }: { rows: Stage[] }) {
  const sec = (v: Num) => v == null ? "—" : v.toFixed(1) + "초";
  return <details className="performance-details">
    <summary>최근 30일 분석 시간과 실패율</summary>
    <Table<Stage> rows={rows} rowKey={s => s.stage} empty="최근 30일 완료된 분석이 없습니다." columns={[
      { key: "stage", label: "단계", width: "36%", long: true, render: r => stages[r.stage] ?? r.stage },
      { key: "count", label: "시도", width: "12%", align: "num", render: r => r.count },
      { key: "p50", label: "중앙값", width: "18%", align: "num", render: r => sec(r.p50_s) },
      { key: "p95", label: "95백분위", width: "18%", align: "num", render: r => sec(r.p95_s) },
      { key: "fail", label: "실패율", width: "16%", align: "num", render: r => fmtPct(r.failure_rate) },
    ]} />
  </details>;
}

export function PolicyTrial({ data }: { data: Trial }) {
  const [tab, setTab] = useState<Tab>("short");
  const [date, setDate] = useState("");
  const day = data.recent.find(r => r.date === date) ?? data.recent[0];
  const books = tab === "legacy" ? data.books.filter(b => /^[ABC]/.test(b.id))
    : [...data.books, ...data.controls].filter(b => b.id.startsWith(tab + "-"));
  return <section aria-label="가상 매매정책" className="policy-trial">
    <div className="trial-bar">
      <h3 className="perf-sub">가상 매매정책</h3>
      <Chip tone={data.enabled ? "ok" : "muted"}>{data.enabled ? "기록 설정 켜짐" : "기록 설정 꺼짐"}</Chip>
      <span className="perf-note">주문 없음 · {data.days}거래일 · 왕복 {data.cost_bp}bp</span>
    </div>
    {data.days > 0 && <>
      <AllocationReview recent={data.recent} day={day} onDate={setDate} />
      {data.auto_books?.length ? <>
        <h3 className="perf-sub">AI 자동 · 상한별 가상 성과</h3>
        <p className="perf-note">장전 선택에 종목당 상한과 관망 조건을 각각 적용한 가상 결과입니다. 실제 계좌에서는 선택한 정책과 계좌 위험 한도를 함께 적용합니다.</p>
        <Books rows={data.auto_books} />
      </> : null}
      <h3 className="perf-sub">고정 정책별 가상 성과</h3>
    </>}
    <div className="segment" role="group" aria-label="정책 비교 기간">
      {(Object.keys(labels) as Tab[]).map(k => <button type="button" className="segment-btn" key={k}
        aria-pressed={tab === k} onClick={() => setTab(k)}>{labels[k]}</button>)}
    </div>
    <p className="perf-note">{tab === "legacy" ? "기존 후보에서 국면 유지, 상대 강도 허용, 이틀 회복을 비교합니다."
      : "최대 " + (tab === "short" ? 5 : 20) + "거래일 보유 · 2종목 한도 · 전원 관망 시 조건부 편입형만 안전 검사를 통과한 1위를 담습니다."}</p>
    {data.days ? <>
      <Books rows={books} />
      {tab !== "legacy" && <>
        <Effects data={data.pairs[tab]} horizon={tab} />
        <Reasons day={day} horizon={tab} />
      </>}
    </> : <p>{data.enabled ? "첫 거래일 기록을 기다리고 있습니다." : "전진 비교 기록이 없습니다. 설정 파일의 policy_trial.enabled로 기록 여부를 정합니다."}</p>}
    <Timing rows={data.stages} />
  </section>;
}
