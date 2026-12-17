import { act } from "react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const m = vi.hoisted(() => {
  const series = { setData: vi.fn(), createPriceLine: vi.fn(() => ({})), removePriceLine: vi.fn() };
  const chart = {
    addSeries: vi.fn(() => series),
    removeSeries: vi.fn(),
    applyOptions: vi.fn(),
    remove: vi.fn(),
    timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
  };
  return { series, chart };
});
vi.mock("lightweight-charts", () => ({
  createChart: vi.fn(() => m.chart),
  createSeriesMarkers: vi.fn(() => ({ setMarkers: vi.fn(), detach: vi.fn() })),
  LineSeries: { type: "Line" },
}));

import { Performance } from "../performance/Performance.tsx";
import { clearResourceCache } from "../../lib/cache";
import { setEventsClient, type EventsClient } from "../../lib/sse";
import { installFakeFetch, type FakeFetch } from "../../test/fakeFetch";
import { flush, render } from "../../test/render";
import {
  fixtureCalibration,
  fixtureCompare,
  fixtureFoScorecard,
  fixtureMemory,
  fixturePerfAccounts,
  fixturePerformance,
  fixtureRlExperimentDetail,
  fixtureRlExperiments,
  fixtureRlShadow,
  fixtureRlReport,
  fixtureShadow,
} from "../../test/fixtures/performance";

let ff: FakeFetch | null = null;
const stub: EventsClient = { subscribe: () => () => {}, status: () => ({ connected: true, since: 0 }), close() {} };

beforeEach(() => {
  vi.clearAllMocks();
  clearResourceCache();
  setEventsClient(stub);
});
afterEach(() => {
  ff?.restore();
  ff = null;
});

type Routes = Parameters<typeof installFakeFetch>[0];
function routes(over: Routes = {}): Routes {
  return {
    "GET /api/accounts": fixturePerfAccounts(),
    "GET /api/analytics/performance": fixturePerformance(),
    "GET /api/analytics/performance/compare": fixtureCompare(),
    "GET /api/analytics/calibration": fixtureCalibration(),
    "GET /api/analytics/shadow": fixtureShadow(),
    "GET /api/analytics/rl/report": fixtureRlReport(),
    "GET /api/analytics/rl/experiments": fixtureRlExperiments(),
    "GET /api/analytics/rl/experiments/rl-007": fixtureRlExperimentDetail(),
    "GET /api/analytics/rl/shadow": fixtureRlShadow(),
    "GET /api/analytics/memory": (u: URL) =>
      u.searchParams.get("q") ? fixtureMemory({ query: { ticker: "005930", entry_id: 1, market: "KR" }, warmup: true, breaker: "임베딩 장애" }) : fixtureMemory(),
    "GET /api/analytics/fo/scorecard": fixtureFoScorecard(),
    ...over,
  };
}

type Page = Parameters<typeof Performance>[0]["page"];
async function mount(r: Routes, page: Page = "performance", path = "/performance") {
  ff = installFakeFetch(r);
  const out = render(
    <MemoryRouter initialEntries={[path]}>
      <Performance page={page} />
      <LocationProbe />
    </MemoryRouter>,
  );
  await flush();
  await flush();
  return out;
}
function LocationProbe() {
  const { search, hash } = useLocation();
  const navigate = useNavigate();
  return <><i data-performance-search={search} data-performance-hash={hash} /><button onClick={() => navigate(-1)}>이전 조건</button></>;
}
const currentSearch = () => new URLSearchParams(document.querySelector("[data-performance-search]")!.getAttribute("data-performance-search")!);

const section = (id: string) => document.getElementById(id) as HTMLElement | null;
const callsTo = (path: string) => ff!.calls.map((c) => new URL(c.url, "http://localhost")).filter((u) => u.pathname === `/api${path}`);
function button(root: ParentNode, text: string) {
  return Array.from(root.querySelectorAll("button")).find((b) => b.textContent?.trim() === text) as HTMLButtonElement;
}
function type(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

describe("성과 화면", () => {
  test("성과 페이지: 섹션(개요·계좌 비교)은 데이터 전에 바로 그려지고, 로드 뒤 지표·비교 「NAV 없음」·벤치마크 선이 보인다 — 다른 페이지 절은 없고 부르지도 않는다", async () => {
    ff = installFakeFetch(routes());
    render(
      <MemoryRouter>
        <Performance />
      </MemoryRouter>,
    );
    for (const id of ["performance-overview", "compare"]) expect(section(id)).not.toBeNull();
    for (const id of ["calibration", "shadow", "rl", "memory"]) expect(section(id)).toBeNull();
    await flush();
    await flush();
    for (const p of ["/analytics/calibration", "/analytics/shadow", "/analytics/rl/report", "/analytics/rl/experiments", "/analytics/memory"]) expect(callsTo(p)).toHaveLength(0);
    const overview = section("performance-overview")!;
    expect(overview.querySelector("h2")!.textContent).toBe("수익률·위험");
    const kpi = overview.querySelector('dl.stats[data-size="kpi"]')!;
    expect(Array.from(kpi.querySelectorAll("dt")).map((e) => e.textContent)).toEqual(["수익률", "최대 낙폭(MDD)", "Sortino", "회전율", "토론 수렴율"]);
    expect(overview.textContent).toContain("5.23%");
    expect(overview.textContent).toContain("42.00%");
    expect(overview.textContent).toContain("75.00%");
    expect(overview.textContent).toContain("판정 분포");
    expect(overview.textContent).toContain("매수 3");
    // 본 NAV 1개 + 벤치마크 2개(quant null 은 건너뜀)
    expect(m.chart.addSeries).toHaveBeenCalledTimes(3);
    // 벤치마크가 있으면 NAV 를 시작=1.0 으로 정규화해 같은 축에(첫 setData 가 본선)
    const navData = (m.series.setData.mock.calls[0] as unknown[])[0] as { value: number }[];
    expect(navData[0].value).toBe(1);
    expect(navData.at(-1)!.value).toBeCloseTo(1.0523);
    expect(overview.textContent).toContain("시작=1.0");
    expect(section("compare")!.textContent).toContain("기록 없음");
    expect(section("compare")!.querySelector("table")).not.toBeNull();
    const perf = callsTo("/analytics/performance")[0];
    expect(perf.search).toBe("?account_id=paper-1&market=KR&days=30");
  });

  test("URL 계좌·시장·기간을 첫 조회와 페이지 탭에 보존한다", async () => {
    await mount(routes(), "performance", "/performance?account_id=paper-1&market=US&days=90#performance-overview");
    expect(callsTo("/analytics/performance")[0].search).toBe("?account_id=paper-1&market=US&days=90");
    expect((document.querySelector('select[aria-label="시장"]') as HTMLSelectElement).value).toBe("US");
    for (const link of Array.from(document.querySelectorAll<HTMLAnchorElement>(".page-tabs a"))) {
      expect(new URL(link.href).search).toBe("?account_id=paper-1&market=US&days=90");
    }
    expect(document.querySelector("[data-performance-hash]")!.getAttribute("data-performance-hash")).toBe("#performance-overview");
  });

  test("잘못된 계좌·미지원 시장·기간을 유효한 기본값으로 보정한다", async () => {
    await mount(routes(), "performance", "/performance?account_id=deleted&market=EU&days=-1");
    expect(currentSearch().get("account_id")).toBe("paper-1");
    expect(currentSearch().get("market")).toBe("KR");
    expect(currentSearch().get("days")).toBe("30");
    expect(callsTo("/analytics/performance")[0].search).toBe("?account_id=paper-1&market=KR&days=30");
  });

  test("계좌 목록이 늦게 도착해도 URL 선택을 기본값으로 덮어쓰지 않는다", async () => {
    let release!: (value: unknown) => void;
    const wait = new Promise((resolve) => { release = resolve; });
    await mount(routes({ "GET /api/accounts": () => wait }), "performance", "/performance?account_id=paper-fo&market=KR&days=365");
    expect(currentSearch().get("account_id")).toBe("paper-fo");
    expect(callsTo("/analytics/performance")).toHaveLength(0);
    await act(async () => release(fixturePerfAccounts(true)));
    await flush();
    expect(currentSearch().get("account_id")).toBe("paper-fo");
    expect(callsTo("/analytics/performance")[0].search).toBe("?account_id=paper-fo&market=KR&days=365");
  });

  test("필터 변경을 주소에 저장하고 뒤로가기로 이전 기간을 복원한다", async () => {
    await mount(routes(), "performance", "/performance?account_id=paper-1&market=US&days=90");
    act(() => button(section("performance-overview")!, "365일").click());
    await flush();
    expect(currentSearch().get("days")).toBe("365");
    act(() => button(document, "이전 조건").click());
    await flush();
    expect(currentSearch().get("days")).toBe("90");
    expect(button(section("performance-overview")!, "90일").getAttribute("aria-pressed")).toBe("true");
    expect(callsTo("/analytics/performance").at(-1)!.searchParams.get("market")).toBe("US");
  });

  test("고급 분석은 의미를 설명하며 기본 접힘 상태로 시작한다", async () => {
    await mount(routes(), "analysis");
    for (const id of ["calibration", "shadow", "rl"]) {
      const details = section(id)!.querySelector("details")!;
      expect(details).not.toBeNull();
      expect(details.open).toBe(false);
      expect(details.querySelector("summary")!.textContent).toMatch(/판정 보정|기준선 비교|강화학습/);
      expect(details.querySelector("summary small")!.textContent!.length).toBeGreaterThan(10);
    }
  });

  test("현물 계좌를 선택한 동안은 다른 파생 계좌가 있어도 성적표를 표시하지 않는다", async () => {
    await mount(routes({ "GET /api/accounts": fixturePerfAccounts(true) }));
    expect(section("fo-scorecard")!.hidden).toBe(true);
    expect(callsTo("/analytics/fo/scorecard")).toHaveLength(0);
  });

  test("지표가 null 이면 「—」 아래 「산출 자료 부족」, 판정 분포가 비면 줄을 그리지 않고, 계좌 비교가 전부 비면 표 대신 「30일 기록 없음」", async () => {
    const none = { return: null, mdd: null, sortino: null, days: null, start: null, end: null };
    const c = fixtureCompare();
    await mount(
      routes({
        "GET /api/analytics/performance": fixturePerformance({ metrics: none, turnover: null, convergence_rate: null, decision_distribution: {} }),
        "GET /api/analytics/performance/compare": { ...c, rows: (c.rows as { metrics: unknown }[]).map((r) => ({ ...r, metrics: null })) },
      }),
    );
    const overview = section("performance-overview")!;
    expect(overview.querySelectorAll("dl.stats .stat-sub").length).toBe(5);
    expect(overview.querySelector("dl.stats .stat-sub")!.textContent).toBe("산출 자료 부족");
    expect(overview.textContent).not.toContain("판정 분포");
    expect(section("compare")!.querySelector("table")).toBeNull();
    expect(section("compare")!.textContent).toContain("30일 기록 없음");
  });

  test("고급 분석 페이지: 판정 보정·기준선 비교·강화학습 절만 — 개요·복기는 부르지 않는다", async () => {
    await mount(routes(), "analysis");
    for (const id of ["calibration", "shadow", "rl"]) expect(section(id)).not.toBeNull();
    for (const id of ["performance-overview", "compare", "memory"]) expect(section(id)).toBeNull();
    expect(callsTo("/analytics/performance")).toHaveLength(0);
    expect(callsTo("/analytics/memory")).toHaveLength(0);
    expect(section("calibration")!.textContent).toContain("표본 부족");
    expect(section("shadow")!.textContent).toContain("표본 부족(n < 20)");
    // RL 은 Stats 격자(모델: 버전·백엔드·스텝·저장일 / 섀도 집계)
    const rl = section("rl")!;
    expect(rl.textContent).toContain("rl-007");
    const dts = Array.from(rl.querySelectorAll("dl.stats dt")).map((e) => e.textContent);
    expect(dts).toEqual(expect.arrayContaining(["버전", "백엔드", "스텝", "저장일", "제안", "적용", "만기", "평균 비중 LLM / RL", "실현 합 RL / LLM"]));
    // realized_*_sum 은 weight × price_return 합(분수 수익률) → 퍼센트
    expect(rl.textContent).toContain("2.10% / 1.50%");
    // bias 는 signal 평균 − realized_sign 평균(차이값, 퍼센트 아님)
    expect(section("calibration")!.textContent).toContain("+0.12");
    expect(Array.from(document.querySelectorAll(".page-tabs a")).map((e) => e.textContent)).toEqual(["성과", "복기", "고급 분석"]);
  });

  test("추가 분석 페이지에도 계좌·시장 필터가 있고, 시장을 US 로 바꾸면 섀도·RL 을 US 로 다시 읽는다", async () => {
    await mount(routes(), "analysis");
    const select = document.querySelector('[data-page="analysis"] select[aria-label="시장"]') as HTMLSelectElement | null;
    expect(select).not.toBeNull();
    expect(document.querySelector('[data-page="analysis"] select[aria-label="계좌"]')).not.toBeNull();
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!;
    act(() => {
      setter.call(select, "US");
      select!.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();
    expect(callsTo("/analytics/shadow").at(-1)!.search).toBe("?market=US");
    expect(callsTo("/analytics/rl/report").at(-1)!.search).toBe("?account_id=paper-1&market=US");
  });

  test("강화학습 가상 거래는 선택한 시장의 행만 표시한다", async () => {
    const data = fixtureRlShadow();
    const us = { ...data.rows[0], id: 3, ticker: "AAPL", name: "합성 미국종목", market: "US" };
    await mount(routes({ "GET /api/analytics/rl/shadow": { rows: [...data.rows, us] } }), "analysis");
    expect(section("rl")!.textContent).toContain("005930 삼성전자");
    expect(section("rl")!.textContent).not.toContain("AAPL");
    const select = document.querySelector('select[aria-label="시장"]') as HTMLSelectElement;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "US");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();
    expect(section("rl")!.textContent).toContain("AAPL");
    expect(section("rl")!.textContent).not.toContain("005930 삼성전자");
  });

  test("RL 섀도 거래 표(/analytics/rl/shadow?account_id=&days=30)와 실험 행 펼침(/rl/experiments/{version})", async () => {
    await mount(routes(), "analysis");
    const rl = section("rl")!;
    expect(callsTo("/analytics/rl/shadow")[0].search).toBe("?account_id=paper-1&days=30");
    const tables = rl.querySelectorAll("table");
    const shadow = Array.from(tables).find((t) => t.textContent?.includes("005930"))!;
    expect(Array.from(shadow.querySelectorAll("thead th")).map((e) => e.textContent)).toEqual(["시각", "종목", "모델", "비중 LLM / RL", "적용", "수익률", "실현 RL / LLM"]);
    expect(shadow.textContent).toContain("8.00% / 6.00%");
    expect(shadow.textContent).toContain("005930 삼성전자"); // 종목 코드+이름(rows[].name)
    expect(shadow.querySelector('.chip[data-tone="ok"]')!.textContent).toBe("적용");
    // 실험 펼침
    const exp = Array.from(tables).find((t) => t.textContent?.includes("rl-006"))!;
    expect(callsTo("/analytics/rl/experiments/rl-007")).toHaveLength(0);
    await act(async () => (exp.querySelector('button[aria-label="펼치기"]') as HTMLButtonElement).click());
    await flush();
    expect(callsTo("/analytics/rl/experiments/rl-007")).toHaveLength(1);
    const ex = exp.querySelector(".table-expand") as HTMLElement;
    const dts = Array.from(ex.querySelectorAll("dl.stats dt")).map((e) => e.textContent);
    expect(dts).toEqual(expect.arrayContaining(["학습 기간", "스텝", "시드", "폴드", "지평(일)"]));
    expect(ex.textContent).toContain("2025-01-02 ~ 2026-10-31");
    const sum = ex.querySelector("table")!;
    expect(Array.from(sum.querySelectorAll("thead th")).map((e) => e.textContent)).toEqual(["정책", "표본 수(n)", "수익 평균", "수익 표준편차", "최대 낙폭(MDD) 평균", "소르티노 평균"]);
    expect(sum.textContent).toContain("RL");
    expect(sum.textContent).toContain("3.10%");
  });

  test("섀도 기준선이 전부 표본 부족이면 표 대신 한 줄 「기준선 n개 · 표본 x/20 — 20쌍부터 집계」", async () => {
    const few = fixtureShadow({ pairs: { candidates_1n: { n: 5, mean_diff: null, ci_low: null, ci_high: null }, quant_topn: { n: 2, mean_diff: null, ci_low: null, ci_high: null } } });
    await mount(routes({ "GET /api/analytics/shadow": few }), "analysis");
    const sh = section("shadow")!;
    expect(sh.textContent).toContain("기준선 2개 · 표본 5/20 — 20쌍부터 집계");
    expect(sh.textContent).not.toContain("표본 부족(n <");
    expect(sh.querySelectorAll("table")).toHaveLength(1); // 최근 10일 표만
  });

  test("기간 「90일」 을 누르면 days=90 으로 다시 부른다", async () => {
    await mount(routes());
    const btn = button(section("performance-overview")!, "90일");
    expect(btn.getAttribute("aria-pressed")).toBe("false");
    act(() => btn.click());
    await flush();
    expect(btn.getAttribute("aria-pressed")).toBe("true");
    expect(callsTo("/analytics/performance").at(-1)!.searchParams.get("days")).toBe("90");
    expect(callsTo("/analytics/performance/compare").at(-1)!.searchParams.get("days")).toBe("90");
  });

  test("시장 선택을 US 로 바꾸면 market=US 로 다시 부른다", async () => {
    await mount(routes());
    const select = section("performance-overview")!.querySelector('select[aria-label="시장"]') as HTMLSelectElement;
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!;
    act(() => {
      setter.call(select, "US");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();
    expect(callsTo("/analytics/performance").at(-1)!.searchParams.get("market")).toBe("US");
  });

  test("복기 메모리: 처음엔 q 없이, 「005930」 검색하면 q=005930 으로 부르고 warmup·breaker 를 보인다 — 표는 종목 코드+이름·층 한글·중요도(0~1)", async () => {
    await mount(routes(), "memory");
    expect(section("performance-overview")).toBeNull();
    const first = callsTo("/analytics/memory")[0];
    expect(first.searchParams.has("q")).toBe(false);
    expect(first.searchParams.get("limit")).toBe("20");
    const mem = section("memory")!;
    expect(mem.textContent).toContain("반도체 업황 반등 기대");
    expect(Array.from(mem.querySelectorAll("thead th")).map((e) => e.textContent)).toEqual(["결정일", "종목", "판정", "결과", "층", "중요도(0~1)", "상황 요약"]);
    expect(mem.textContent).toContain("005930 삼성전자");
    expect(mem.textContent).toContain("단기");
    expect(mem.textContent).not.toContain("short");
    type(mem.querySelector('input[aria-label="종목 검색"]') as HTMLInputElement, "005930");
    act(() => button(mem, "검색").click());
    await flush();
    await flush();
    const last = callsTo("/analytics/memory").at(-1)!;
    expect(last.searchParams.get("q")).toBe("005930");
    expect(mem.textContent).toContain("워밍업");
    expect(mem.textContent).toContain("임베딩 장애");
  });

  test("복기 페이지에 ?ticker=005930 으로 들어오면 처음부터 q=005930 으로 부르고 검색창에 채운다(결정 상세 딥링크)", async () => {
    await mount(routes(), "memory", "/performance/memory?ticker=005930");
    const first = callsTo("/analytics/memory")[0];
    expect(first.searchParams.get("q")).toBe("005930");
    expect((section("memory")!.querySelector('input[aria-label="종목 검색"]') as HTMLInputElement).value).toBe("005930");
    expect(section("memory")!.textContent).toContain("워밍업");
  });

  test("벤치마크가 없으면 NAV 는 금액 그대로", async () => {
    const none = { one_over_n: { return: null, series: [] }, buy_and_hold: { return: null, series: [] }, quant: null, benchmark_universe: [] };
    await mount(routes({ "GET /api/analytics/performance": fixturePerformance({ benchmarks: none }) }));
    expect(m.chart.addSeries).toHaveBeenCalledTimes(1);
    const navData = (m.series.setData.mock.calls[0] as unknown[])[0] as { value: number }[];
    expect(navData[0].value).toBe(10_000_000);
  });

  test("fo 계좌가 없으면 파생 성적표 절은 hidden 이고 부르지 않는다", async () => {
    await mount(routes());
    expect(section("fo-scorecard")!.hidden).toBe(true);
    expect(callsTo("/analytics/fo/scorecard")).toHaveLength(0);
  });

  test("fo 계좌가 있으면 파생 성적표를 보인다", async () => {
    await mount(routes({ "GET /api/accounts": fixturePerfAccounts(true) }), "performance", "/performance?account_id=paper-fo&market=KR&days=90");
    const fo = section("fo-scorecard")!;
    expect(fo.hidden).toBe(false);
    expect(fo.textContent).toContain("55.56%");
    expect(Array.from(fo.querySelectorAll('dl.stats[data-size="kpi"] dt')).map((e) => e.textContent)).toEqual(["결정", "만기", "적중률", "계약 손익"]);
    expect(callsTo("/analytics/fo/scorecard")).toHaveLength(1);
  });

  test("한 절의 오류는 그 절에 그대로 보인다", async () => {
    await mount(
      routes({
        "GET /api/analytics/calibration": () => new Response(JSON.stringify({ detail: "보정 계산 실패" }), { status: 500, headers: { "Content-Type": "application/json" } }),
      }),
      "analysis",
    );
    const cal = section("calibration")!;
    expect(cal.textContent).toContain("조회에 실패했습니다");
    expect(cal.textContent).toContain("보정 계산 실패");
    expect(section("shadow")!.textContent).toContain("표본 부족(n < 20)");
  });
});

test("가상 매매 정책과 AI 토론은 기간별로 분리하고 분석 실패를 관망으로 세지 않는다", async () => {
  const stat = { n: 3, mean: 0.012, ci_low: null, ci_high: null };
  const pair = { selection: stat, debate: stat, abstention: { ...stat, avoided: .02, missed: .04 }, market: {}, missing: 1 };
  const pick = { ticker: "SYN", rank: 1, action: "HOLD", horizon: "short", target: null,
    holding_days: 4, gaps: ["실적 미제공"], reason: "재료 소진", catalyst: "신제품",
    risk: "저유동성", response: "거래대금 반론 수용", evidence: ["price"], invalidation: "실적 하락" };
  const trial = { enabled: true, days: 11, cost_bp: 30,
    books: ["A1", "short-half-5-force", "mid-flat-10-pass"].map(id => ({ id, trades: 1, return_pct: .03, fills: [] })),
    controls: [], pairs: { short: pair, mid: pair },
    auto_books: [{ id: "auto-5-pass", trades: 1, return_pct: .0189, fills: [] }],
    recent: [
      { date: "2026-11-04", status: "error", failure: "critique / TimeoutError", initial: [], final: [], critique: [] },
      { date: "2026-11-03", status: "ok", missing_history: 2, recovered_bars: 11,
        allocation: { variant: "mid-half-10-force", reason: "합성 선택 근거", rebuttal: "합성 반론 검토" }, initial: [pick], final: [pick], critique: [{...pick, objection: "거래대금 감소"}] },
    ], stages: [{ stage: "initial", count: 5, failure_rate: .4, p50_s: 30, p95_s: 80 }] };
  await mount(routes({ "GET /api/analytics/shadow": { ...fixtureShadow(), trial } }), "analysis");
  const root = section("shadow")!;
  for (const label of ["가상 매매정책", "위험 시 절반", "조건부 편입", "분석 실패", "표본 부족", "40.00%"]) {
    expect(root.textContent).toContain(label);
  }
  const select = root.querySelector<HTMLSelectElement>('select[aria-label="판단일"]')!;
  act(() => { select.value = "2026-11-03"; select.dispatchEvent(new Event("change", { bubbles: true })); });
  expect(root.textContent).toContain("AI 자동");
  expect(root.textContent).toContain("1.89%");
  expect(root.textContent).toContain("합성 선택 근거");
  expect(root.textContent).toContain("합성 반론 검토");
  expect(root.textContent).not.toContain("mid-half-10-force");
  expect(root.textContent).toContain("일봉 11건 보완");
  expect(root.textContent).toContain("이력 부족 2종목");
  expect(root.textContent).toContain("거래대금 감소");
  expect(root.textContent).toContain("거래대금 반론 수용");
  act(() => Array.from(root.querySelectorAll("button")).find(b => b.textContent === "중기")!.click());
  expect(root.textContent).not.toContain("거래대금 반론 수용");
  expect(root.textContent).toContain("시장 무관");
  expect(callsTo("/analytics/shadow")).toHaveLength(1);
});
