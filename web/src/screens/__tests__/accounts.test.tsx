import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test } from "vitest";
import { Accounts } from "../accounts/Accounts.tsx";
import { tokenStore } from "../../lib/api";
import { clearResourceCache } from "../../lib/cache";
import { setEventsClient, type EventsCallback, type EventsClient, type EventSnapshot } from "../../lib/sse";
import { installFakeFetch, type FakeFetch } from "../../test/fakeFetch";
import { flush, render } from "../../test/render";
import { fixtureAccounts, fixtureFoSummary, fixtureOverview } from "../../test/fixtures/accounts";

let ff: FakeFetch | null = null;
const stub: EventsClient = { subscribe: () => () => {}, status: () => ({ connected: true, since: 0 }), close() {} };

beforeEach(() => {
  clearResourceCache();
  tokenStore.set("tok");
  setEventsClient(stub);
});
afterEach(() => {
  ff?.restore();
  ff = null;
});

type Routes = Parameters<typeof installFakeFetch>[0];
function routes(over: Routes = {}): Routes {
  return {
    "GET /api/accounts/overview": fixtureOverview(),
    "GET /api/accounts": fixtureAccounts(),
    "GET /api/fo/summary": fixtureFoSummary(),
    ...over,
  };
}
const json = (body: unknown, status: number) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

async function mount(r: Routes) {
  ff = installFakeFetch(r);
  const out = render(
    <MemoryRouter>
      <Accounts />
    </MemoryRouter>,
  );
  await flush();
  return out;
}
const section = (id: string) => document.getElementById(id) as HTMLElement;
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
const patches = () => ff!.calls.filter((c) => c.init?.method === "PATCH");
const bodyOf = (c: { init?: RequestInit }) => JSON.parse(String(c.init!.body));
const dialog = () => document.querySelector('[role="dialog"]') as HTMLElement;

describe("계좌·보유 통합 화면", () => {
  test("환경·통화별 전체 손익을 펼치면 보유분과 누적 실현분을 확인할 수 있다", async () => {
    const { paper, real } = fixtureOverview().by_env;
    await mount(routes({ "GET /api/accounts/overview": fixtureOverview({ by_env: {
      paper: {
        ...paper,
        krw: { ...paper.krw, unrealized_pnl: "3000", total_pnl: "-700" },
        usd: { ...paper.usd, unrealized_pnl: "-2.75", total_pnl: null },
      },
      real: { ...real, krw: { ...real.krw, unrealized_pnl: 0, total_pnl: "0" } },
    } }) }));
    const kpi = (env: string, currency: string) =>
      section("overview").querySelector(`[data-overview-env="${env}"] [data-kpi="${currency}"]`)!;
    const krw = kpi("paper", "krw");
    expect(krw.textContent).toContain("당일 손익 +120,000원");
    const details = krw.querySelector("details");
    expect(details?.open).toBe(false);
    const summary = details!.querySelector("summary")!;
    expect(summary.textContent).toBe("전체 손익 -700원");
    summary.click();
    expect(details!.open).toBe(true);
    expect(details!.textContent).toContain("보유 평가손익 +3,000원");
    expect(details!.textContent).toContain("누적 실현손익 -3,700원");
    const usd = kpi("paper", "usd").querySelector("details")!;
    expect(usd.open).toBe(false);
    expect(usd.querySelector("summary")!.textContent).toBe("전체 손익 —");
    usd.querySelector("summary")!.click();
    expect(usd.textContent).toContain("보유 평가손익 -$2.75");
    expect(usd.textContent).toContain("누적 실현손익 —");
    expect(kpi("real", "krw").textContent).toContain("누적 실현손익 0원");
    expect(kpi("real", "usd").textContent).toContain("전체 손익 —");
    summary.click();
    expect(details!.open).toBe(false);
  });

  test("계좌 표의 전체 손익은 시장별로 펼쳐지며 옛 응답은 미확인으로 남는다", async () => {
    const [paper, real] = fixtureAccounts();
    await mount(routes({ "GET /api/accounts": [
      { ...paper, pnl_by_market: {
        KR: { unrealized_pnl: 0, total_pnl: "2300" },
        US: { unrealized_pnl: "18.126", total_pnl: "20.131" },
      } },
      { ...real, markets: ["US"], currency: "USD" },
    ] }));
    const table = section("overview").querySelector("table")!;
    const headings = Array.from(table.tHead!.rows[0].cells, (c) => c.textContent);
    const total = headings.indexOf("전체 손익");
    expect(headings[total - 1]).toBe("당일 손익");
    expect(headings).not.toContain("보유 평가손익");
    const [mixed, legacy] = Array.from(table.tBodies[0].rows);
    const [kr, us] = Array.from(mixed.cells[total].querySelectorAll("details"));
    expect(kr.querySelector("summary")!.textContent).toBe("KR +2,300원");
    expect(us.querySelector("summary")!.textContent).toBe("US +$20.13");
    us.querySelector("summary")!.click();
    expect(us.open).toBe(true);
    expect(kr.open).toBe(false);
    expect(us.textContent).toContain("보유 평가손익 +$18.13");
    expect(us.textContent).toContain("누적 실현손익 +$2.01");
    expect(legacy.cells[total].textContent).toBe("—");
  });

  test.each(["positions", "orders"] as const)("%s 갱신 시 합계와 계좌 행 모두 최신 자료를 읽는다", async (key) => {
    const listeners = new Set<EventsCallback>();
    setEventsClient({ ...stub, subscribe(cb) { listeners.add(cb); return () => listeners.delete(cb); } });
    let nav = "12001";
    const { paper } = fixtureOverview().by_env;
    await mount(routes({
      "GET /api/accounts": () => [{ ...fixtureAccounts()[0], nav }],
      "GET /api/accounts/overview": () => fixtureOverview({ by_env: { paper: { ...paper, krw: { ...paper.krw, nav } } } }),
    }));
    nav = "12002";
    act(() => listeners.forEach((cb) => cb([key], {} as EventSnapshot)));
    await flush();
    expect(section("overview").querySelector('[data-kpi="krw"]')!.textContent).toContain("12,002원");
    expect(section("overview").querySelector("tbody")!.textContent).toContain("12,002원");
  });

  test("paused 면 모드 옆 「(전체 일시정지로 신규 진입·판단 매도·승인 중지, 위험 청산 계속)」, 아니면 없음", async () => {
    await mount(routes({ "GET /api/accounts": fixtureAccounts().map((a) => ({ ...a, paused: true })) }));
    expect(document.body.textContent).toContain("(전체 일시정지로 신규 진입·판단 매도·승인 중지, 위험 청산 계속)");
  });

  test("paused 아니면 「(전체 일시정지로 신규 진입·판단 매도·승인 중지, 위험 청산 계속)」 없음", async () => {
    await mount(routes());
    expect(document.body.textContent).not.toContain("전체 일시정지로 신규 진입·판단 매도·승인 중지, 위험 청산 계속");
  });

  test("섹션 컨테이너는 데이터 전에 있고, 합계·환율 줄을 그린다", async () => {
    ff = installFakeFetch(routes());
    render(
      <MemoryRouter>
        <Accounts />
      </MemoryRouter>,
    );
    expect(section("overview")).not.toBeNull();
    expect(section("fo-positions")).not.toBeNull();
    await flush();
    const ov = section("overview");
    expect(ov.querySelector('[data-overview-env="paper"]')?.textContent).toContain("10,000,000");
    expect(ov.querySelector('[data-overview-env="paper"]')?.textContent).toContain("+120,000");
    expect(ov.textContent).toContain("2,500.50");
    expect(ov.textContent).toContain("적용 환율 USD/KRW 1,385.50 (11월 4일 종가) → 환산 합계 13,464,443");
  });

  test("fx 가 없으면 「환율 없음」", async () => {
    await mount(routes({ "GET /api/accounts/overview": fixtureOverview({ fx: null }) }));
    const ov = section("overview");
    expect(ov.textContent).toContain("환율 없음");
    expect(ov.textContent).not.toContain("환산 합계");
  });

  test("전역 재개 버튼: 실전 auto 가 있으면 재입력 대화상자 → PATCH /settings/paused {value:false, confirm:'real-1'}; 일시정지는 확인 없이 {value:true}", async () => {
    let paused = true;
    let overviewGets = 0;
    let accountGets = 0;
    await mount(
      routes({
        "GET /api/accounts/overview": () => {
          overviewGets += 1;
          return fixtureOverview({ paused });
        },
        "GET /api/accounts": () => {
          accountGets += 1;
          return fixtureAccounts().map((a) => ({ ...a, paused })); // 전역 paused 는 /accounts 행마다 실린다
        },
        "PATCH /api/settings/paused": (_u: URL, init?: RequestInit) => {
          paused = JSON.parse(String(init!.body)).value;
          return { paused };
        },
      }),
    );
    const ov = section("overview");
    act(() => button(ov, "전체 자동매매 재개").click());
    expect(button(dialog(), "확인").disabled).toBe(true);
    type(dialog().querySelector("input") as HTMLInputElement, "real-1");
    act(() => button(dialog(), "확인").click());
    await flush();
    expect(patches()).toHaveLength(1);
    expect(patches()[0].url).toBe("/api/settings/paused");
    expect(bodyOf(patches()[0])).toEqual({ value: false, confirm: "real-1" });
    expect(overviewGets).toBe(2);
    expect(accountGets).toBe(2);
    expect(dialog()).toBeNull();

    act(() => button(ov, "전체 자동매매 일시정지").click());
    expect(dialog().querySelector("input")).toBeNull();
    act(() => button(dialog(), "확인").click());
    await flush();
    expect(patches()).toHaveLength(2);
    expect(bodyOf(patches()[1])).toEqual({ value: true });
    expect(button(ov, "전체 자동매매 재개")).toBeTruthy();
  });

  test("모의만이면 재개는 confirm 없이 {value:false}; 400 이면 버튼 아래 한 줄 오류", async () => {
    await mount(
      routes({
        "GET /api/accounts/overview": fixtureOverview({ paused: true }),
        "GET /api/accounts": fixtureAccounts()
          .filter((a) => a.env === "paper")
          .map((a) => ({ ...a, paused: true })),
        "PATCH /api/settings/paused": () => json({ detail: "확인이 필요합니다" }, 400),
      }),
    );
    const ov = section("overview");
    act(() => button(ov, "전체 자동매매 재개").click());
    expect(dialog().querySelector("input")).toBeNull();
    act(() => button(dialog(), "확인").click());
    await flush();
    expect(bodyOf(patches()[0])).toEqual({ value: false });
    expect(ov.querySelector('[role="alert"]')!.textContent).toContain("확인이 필요합니다");
  });

  test("계좌 표: 행의 계좌 id 가 /accounts/{id} 로 연결되고 환경·모드·당일·승인 대기를 보인다", async () => {
    const { container } = await mount(routes());
    const links = Array.from(container.querySelectorAll("#overview [data-account-row]")) as HTMLAnchorElement[];
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/accounts/paper-1", "/accounts/real-1"]);
    expect(container.querySelector("#overview a.account-card")).toBeNull();
    const row = links[1].closest("tr, .row-card") as HTMLElement;
    expect(row.textContent).toContain("실전");
    expect(row.textContent).toContain("자동");
    expect(row.textContent).toContain("-45,000");
    expect(row.querySelector('.chip[data-tone="warn"]')!.textContent).toContain("2");
  });

  test("좁은 폭(390) 행 카드에서는 계좌 이름이 제목 줄(.row-card-title)이다", async () => {
    const orig = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { configurable: true, value: 390 });
    try {
      const { container } = await mount(routes());
      const titles = Array.from(container.querySelectorAll("#overview .row-card .row-card-title")).map((t) => t.textContent);
      expect(titles[0]).toContain("paper-1");
      expect(titles[1]).toContain("real-1");
    } finally {
      Object.defineProperty(window, "innerWidth", { configurable: true, value: orig });
    }
  });

  test("합계 띠는 원화·달러·참고(환율·환산 합계) 세 칸 한 묶음", async () => {
    const { container } = await mount(routes());
    const cells = Array.from(container.querySelectorAll("#overview .kpi-strip [data-kpi]"));
    expect(cells.map((c) => c.getAttribute("data-kpi"))).toEqual(["krw", "usd", "fx", "krw", "usd", "fx"]);
    expect(cells[0].textContent).toContain("원화 합계");
    expect(cells[1].textContent).toContain("달러 합계");
    expect(cells[2].textContent).toContain("환율");
  });

  test("파생 계좌는 #fo-positions 카드 묶음 — 모의 칩·모드·NAV/현금·「계좌별 화면 ›」 링크", async () => {
    await mount(routes());
    const fo = section("fo-positions");
    expect(fo.hidden).toBe(false);
    expect(section("overview").querySelector('a[href="/accounts/paper-fo"]')).toBeNull();
    const link = fo.querySelector('a[href="/accounts/paper-fo"]') as HTMLElement;
    expect(link.textContent).toBe("계좌별 화면 ›");
    expect(fo.textContent).toContain("paper-fo");
    expect(fo.textContent).toContain("모의");
    expect(fo.textContent).toContain("모드 끔");
    // NAV·증거금은 /fo/summary(fo_nav_snapshot) — /accounts 의 nav(50,000,000) 가 아니라 50,500,000
    expect(fo.textContent).toContain("50,500,000원");
    expect(fo.textContent).not.toContain("50,000,000");
    expect(fo.textContent).toContain("증거금");
    expect(fo.textContent).toContain("12,000,000원");
    expect(fo.textContent).toContain("23.76%");
    expect(Array.from(fo.querySelectorAll(".chip")).map((c) => c.textContent)).toContain("기록만");
  });

  test("파생 계좌 state=entries_paused 는 「새 진입 멈춤」 칩", async () => {
    await mount(routes({ "GET /api/fo/summary": fixtureFoSummary({ mode: "auto", paused: true, state: "entries_paused" }) }));
    const chips = Array.from(section("fo-positions").querySelectorAll(".chip")).map((c) => c.textContent);
    expect(chips).toContain("새 진입 멈춤");
    expect(chips).not.toContain("기록만");
  });

  test("/fo/summary 가 실패하면 파생 카드는 /accounts 의 NAV·현금으로 그린다", async () => {
    await mount(routes({ "GET /api/fo/summary": json({ detail: "x" }, 500) }));
    const fo = section("fo-positions");
    expect(fo.textContent).toContain("50,000,000원");
    expect(fo.textContent).toContain("현금");
  });

  test("환경별 합계 띠 칸마다 범위와 통화 단위를 표시한다", async () => {
    const { container } = await mount(routes());
    const cells = Array.from(container.querySelectorAll("#overview .kpi-strip [data-kpi]"));
    expect(cells[0].textContent).toContain("모의 1");
    expect(cells[0].textContent).not.toContain("실전");
    expect(cells[0].textContent).toContain("10,000,000원");
    expect(cells[3].textContent).toContain("실전 1");
    expect(cells[3].textContent).toContain("3,000,000원");
    expect(cells[1].textContent).toContain("모의 1");
    expect(cells[1].textContent).not.toContain("실전");
    expect(cells[1].textContent).toContain("$2,500.50");
  });

  test("계좌 표: 헤더 「순자산」, 값에 통화 단위, 승인 대기 0건은 「없음」(경고 칩 아님)", async () => {
    const { container } = await mount(routes());
    const heads = Array.from(container.querySelectorAll("#overview thead th")).map((t) => t.textContent);
    expect(heads).toContain("순자산");
    expect(heads).not.toContain("NAV");
    const rows = Array.from(container.querySelectorAll("#overview tbody tr"));
    expect(rows[0].textContent).toContain("10,000,000원");
    expect(rows[0].textContent).toContain("없음");
    expect(rows[0].querySelector('.chip[data-tone="warn"]')).toBeNull();
    expect(rows[1].textContent).toContain("2건");
  });

  test("파생 계좌만 있으면 표 대신 「현물 계좌 없음」", async () => {
    await mount(routes({ "GET /api/accounts": fixtureAccounts().filter((a) => a.lane === "fo") }));
    expect(section("overview").textContent).toContain("현물 계좌 없음");
    expect(section("overview").querySelector("table")).toBeNull();
  });

  test("파생 계좌가 없으면 #fo-positions 는 hidden", async () => {
    await mount(routes({ "GET /api/accounts": fixtureAccounts().filter((a) => a.lane !== "fo") }));
    expect(section("fo-positions").hidden).toBe(true);
  });

  test("합계 조회가 500 이어도 전역 「일시정지」는 보이고 PATCH {value:true}", async () => {
    await mount(
      routes({
        "GET /api/accounts/overview": () => json({ detail: "fx broken" }, 500),
        "PATCH /api/settings/paused": { paused: true },
      }),
    );
    const ov = section("overview");
    expect(ov.textContent).toContain("합계를 불러오지 못했습니다");
    act(() => button(ov, "전체 자동매매 일시정지").click());
    act(() => button(dialog(), "확인").click());
    await flush();
    expect(bodyOf(patches()[0])).toEqual({ value: true });
  });

  test("계좌 조회가 실패하면 Empty 로 오류를 보인다", async () => {
    await mount(routes({ "GET /api/accounts": () => json({ detail: "db locked" }, 500) }));
    const ov = section("overview");
    expect(ov.textContent).toContain("계좌를 불러오지 못했습니다");
    expect(ov.textContent).toContain("db locked");
  });
});

 test("모의·실전 합계와 환산값은 별도 묶음에만 보이고 혼합 합계는 표시하지 않는다", async () => {
   const base = fixtureOverview();
   await mount(routes({ "GET /api/accounts/overview": { ...base, by_env: {
     paper: { ...base, krw: { nav: "10000000", day_pnl: "120000", accounts: ["paper-1"] }, fx: { ...base.fx, converted_total: "13464442.75" } },
     real: { ...base, krw: { nav: "3000000", day_pnl: "-45000", accounts: ["real-1"] }, usd: { nav: null, day_pnl: null, accounts: [] }, fx: { ...base.fx, converted_total: "3000000" } },
   } } }));
   const paper = document.querySelector('[data-overview-env="paper"]')!;
   const real = document.querySelector('[data-overview-env="real"]')!;
   expect(paper?.textContent).toContain("모의 계좌");
   expect(paper?.textContent).toContain("10,000,000원");
   expect(paper?.textContent).not.toContain("3,000,000원");
   expect(real?.textContent).toContain("실전 계좌");
   expect(real?.textContent).toContain("3,000,000원");
   expect(real?.textContent).not.toContain("$2,500.50");
   expect(section("overview").querySelectorAll(".kpi-strip")).toHaveLength(2);
   expect(Array.from(section("overview").querySelectorAll(".kpi-value")).map((e) => e.textContent)).not.toContain("13,000,000원");
   expect(section("overview").textContent).not.toContain("16,464,443원");
 });

 test("이전 응답에서 모의·실전이 섞인 합계는 숨기고 계좌별 확인을 안내한다", async () => {
   await mount(routes({ "GET /api/accounts/overview": { ...fixtureOverview(), by_env: undefined } }));
   expect(section("overview").textContent).toContain("환경별 합계를 확인할 수 없습니다. 아래 계좌별 자산을 확인하세요.");
   expect(section("overview").querySelector(".kpi-strip")).toBeNull();
 });


test("파생 카드에서 해당 계좌 주문 다리로 직접 이동한다", async () => {
  await mount(routes());
  expect(section("fo-positions").querySelector('a[href="/accounts/paper-fo#fo-legs"]')?.textContent).toBe("주문 진행");
});


test.each([false, true])("인증이 없으면 전체 제어를 안내하고 막는다 (paused=%s)", async (paused) => {
  tokenStore.set("");
  const { container } = await mount(routes({
    "GET /api/accounts": fixtureAccounts().map((a) => ({ ...a, paused })),
    "GET /api/accounts/overview": fixtureOverview({ paused }),
  }));
  const control = container.querySelector(".pause-control")!;
  const action = control.querySelector("button")!;
  expect(action.disabled).toBe(true);
  expect(control.querySelector('a[href="/system/admin#token"]')).not.toBeNull();
  act(() => action.click());
  expect(dialog()).toBeNull();
  expect(patches()).toHaveLength(0);
  act(() => tokenStore.set("saved-fixture"));
  expect(action.disabled).toBe(false);
});
