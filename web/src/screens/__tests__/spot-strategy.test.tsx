import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test } from "vitest";
import { tokenStore } from "../../lib/api";
import { clearResourceCache } from "../../lib/cache";
import { setEventsClient, type EventsCallback } from "../../lib/sse";
import { installFakeFetch, type FakeFetch } from "../../test/fakeFetch";
import { flush, render } from "../../test/render";
import { System } from "../system/System.tsx";
import { controlRows } from "../system/system.ts";

let ff: FakeFetch;
const listeners = new Set<EventsCallback>();
beforeEach(() => {
  clearResourceCache();
  tokenStore.set("test-token");
  setEventsClient({
    subscribe(cb) { listeners.add(cb); return () => { listeners.delete(cb); }; },
    status: () => ({ connected: true, since: 0 }), close() {},
  });
});
afterEach(() => { ff?.restore(); act(() => tokenStore.set("")); listeners.clear(); });

const row = {
  account_id: "demo", market: "KR", env: "paper", mode: "auto", strategy: "legacy",
  revision: "", reason: null, changed_at: null, blocker: null,
};
const real = { ...row, account_id: "live", market: "US", env: "real", mode: "approve",
  strategy: "mid-half-5-pass", revision: "previous" };
const data = { trial_enabled: true, paused: false, selections: [row, real] };
const get = "GET /api/settings/spot-strategy";
const patches = () => ff.calls.filter(c => c.init?.method === "PATCH");
async function mount(over: Parameters<typeof installFakeFetch>[0] = {}) {
  ff = installFakeFetch({ [get]: data, ...over });
  const { container } = render(<MemoryRouter><System page="features" /></MemoryRouter>);
  await flush();
  return container.querySelector<HTMLElement>("#regime")!;
}
const button = (root: ParentNode, name: string) => Array.from(root.querySelectorAll("button")).find(b =>
  b.getAttribute("aria-label") === name || b.textContent?.trim() === name)!;
const click = async (root: ParentNode, name: string) => act(async () => button(root, name).click());
async function typeAt(node: HTMLInputElement | HTMLTextAreaElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), "value")!.set!.call(node, value);
    node.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function choose(root: ParentNode, label: string, value: string) {
  const field = root.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!;
  await act(async () => { field.value = value; field.dispatchEvent(new Event("change", { bubbles: true })); });
}

test("계좌별 정책과 비교 링크를 표시하고 AI 자동 선택은 모의도 최종 확인한 뒤에만 반영한다", async () => {
  let current = data;
  const panel = await mount({
    [get]: () => current,
    "PATCH /api/settings/spot-strategy/demo/KR": () => {
      const saved = { ...row, strategy: "auto-5-pass", revision: "next" };
      current = { ...data, selections: [saved, real] };
      return saved;
    },
  });
  expect(panel.textContent).toContain("계좌별 현물 매매 정책");
  expect(panel.textContent).toContain("기존 정책");
  expect(panel.textContent).toContain("중기");
  expect(panel.querySelector('a[href="/performance/analysis?account_id=live&market=US#shadow"]')).not.toBeNull();
  await click(panel, "demo 국내 정책 변경");
  await click(panel, "AI 자동");
  expect(panel.textContent).toContain("장전");
  await typeAt(panel.querySelector("textarea")!, "  합성 자동  ");
  await click(panel, "변경 내용 확인");
  const dialog = document.querySelector('[role="dialog"]')!;
  expect(dialog.textContent).toContain("5%");
  expect(dialog.textContent).toContain("관망");
  expect(patches()).toHaveLength(0);
  await click(dialog, "확인"); await flush();
  expect(JSON.parse(String(patches()[0].init?.body))).toEqual({
    strategy: "auto-5-pass", reason: "합성 자동", expected_revision: "", allow_force: false,
  });
  expect(panel.textContent).toContain("저장했습니다");
  expect(panel.textContent).toContain("AI 자동");
  expect(panel.querySelector("textarea")).toBeNull();
});

test("실전 직접 선택은 계좌 id와 전원 관망 편입 동의가 모두 필요하다", async () => {
  const panel = await mount({ "PATCH /api/settings/spot-strategy/live/US": {} });
  await click(panel, "live 미국 정책 변경");
  await click(panel, "직접 선택");
  await choose(panel, "보유 기간", "short");
  await choose(panel, "시장 위험", "flat");
  await choose(panel, "종목당 상한", "10");
  await choose(panel, "전원 관망 시", "force");
  await typeAt(panel.querySelector("textarea")!, "합성 변경");
  await click(panel, "변경 내용 확인");
  const dialog = document.querySelector('[role="dialog"]')!;
  await typeAt(dialog.querySelector<HTMLInputElement>('input[type="text"]')!, "live");
  expect(button(dialog, "확인").disabled).toBe(true);
  await act(async () => dialog.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  await typeAt(dialog.querySelector<HTMLInputElement>('input[type="text"]')!, "demo");
  expect(button(dialog, "확인").disabled).toBe(true);
  await typeAt(dialog.querySelector<HTMLInputElement>('input[type="text"]')!, "live");
  expect(patches()).toHaveLength(0);
  await click(dialog, "확인");
  expect(patches()).toHaveLength(1);
  expect(patches()[0].url).toContain("/settings/spot-strategy/live/US");
  expect(JSON.parse(String(patches()[0].init?.body))).toEqual({
    strategy: "short-flat-10-force", allow_force: true, expected_revision: "previous",
    reason: "합성 변경", confirm: "live",
  });
});

test("인증 없거나 미결이면 쓰기 차단, 평가가 꺼져도 기존 정책 복귀 가능", async () => {
  act(() => tokenStore.set(""));
  const panel = await mount({ [get]: {
    ...data, trial_enabled: false, selections: [{ ...row, blocker: "미결 주문 확인" }, real],
  } });
  expect(button(panel, "live 미국 정책 변경").disabled).toBe(true);
  act(() => tokenStore.set("test-token"));
  expect(button(panel, "demo 국내 정책 변경").disabled).toBe(true);
  expect(panel.textContent).toContain("미결 주문 확인");
  await click(panel, "live 미국 정책 변경");
  expect(button(panel, "AI 자동").disabled).toBe(true);
  expect(button(panel, "직접 선택").disabled).toBe(true);
  expect(button(panel, "기존 정책").disabled).toBe(false);
  expect(patches()).toHaveLength(0);
});

test("편집 중 다른 화면에서 바꾼 정책을 덮어쓰지 않는다", async () => {
  let current = data;
  const panel = await mount({ [get]: () => current });
  await click(panel, "demo 국내 정책 변경");
  await click(panel, "AI 자동");
  await typeAt(panel.querySelector("textarea")!, "합성 변경");
  await click(panel, "변경 내용 확인");
  current = { ...data, selections: [{ ...row, strategy: "auto-10-pass", revision: "new" }, real] };
  act(() => listeners.forEach(cb => cb(["control"], {} as Parameters<EventsCallback>[1])));
  await flush();
  const dialog = document.querySelector('[role="dialog"]');
  if (dialog) expect(button(dialog, "확인").disabled).toBe(true);
  expect(panel.textContent).toContain("다시 확인");
  expect(patches()).toHaveLength(0);
});

test("조작 이력에 계좌와 시장, 정책명과 사유를 표시하고 내부 데이터는 노출하지 않는다", () => {
  const [log] = controlRows([{ id: 1, at: "", channel: "web", actor: null, key: "spot_strategy:US:live",
    old: real, new: { ...real, strategy: "auto-10-force", reason: "합성 변경 사유" } }]);
  expect(log.key).toContain("live");
  expect(log.key).toContain("미국");
  expect(log.old).toContain("중기");
  expect(log.new).toContain("AI 자동");
  expect(log.new).toContain("합성 변경 사유");
  expect(log.new).not.toContain("revision");
});

test("직접 선택에서 자동으로 전환하면 종목 5%와 관망 시 현금으로 시작한다", async () => {
  const panel = await mount({ [get]: { ...data, selections: [{ ...real, strategy: "mid-half-10-force" }] } });
  await click(panel, "live 미국 정책 변경");
  await click(panel, "AI 자동");
  expect(panel.querySelector<HTMLSelectElement>('[aria-label="종목당 상한"]')?.value).toBe("5");
  expect(panel.querySelector<HTMLSelectElement>('[aria-label="전원 관망 시"]')?.value).toBe("pass");
  expect(patches()).toHaveLength(0);
});

test("변경 확인 중 승인 모드가 자동으로 바뀌면 확인을 중단한다", async () => {
  let current = data;
  const panel = await mount({ [get]: () => current });
  await click(panel, "live 미국 정책 변경");
  await click(panel, "AI 자동");
  await typeAt(panel.querySelector("textarea")!, "합성 변경");
  await click(panel, "변경 내용 확인");
  current = { ...data, selections: [row, { ...real, mode: "auto" }] };
  act(() => listeners.forEach(cb => cb(["accounts"], {} as Parameters<EventsCallback>[1])));
  await flush();
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(panel.textContent).toContain("다시 확인");
  expect(patches()).toHaveLength(0);
});

test("사용량 제한과 기존 보유분의 진입 한도를 구분한다", async () => {
  const panel = await mount({
    "GET /api/system/usage": { throttle: { enabled: true, state: "soft", reason: "합성 7일 사용률 84%" } },
  });
  expect(panel.textContent).toContain("새 장전 분석 보류");
  expect(panel.textContent).toContain("합성 7일 사용률 84%");
  await click(panel, "demo 국내 정책 변경");
  await click(panel, "AI 자동");
  expect(panel.textContent).toContain("기존 보유분과 미체결 매수");
  expect(panel.textContent).toContain("단순 만기");
  expect(patches()).toHaveLength(0);
});
