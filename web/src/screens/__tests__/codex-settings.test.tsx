import { act } from "react";
import { afterEach, beforeEach, expect, test } from "vitest";
import { CodexDebate } from "../system/CodexDebate";
import { tokenStore } from "../../lib/api";
import { clearResourceCache } from "../../lib/cache";
import { setEventsClient } from "../../lib/sse";
import { installFakeFetch, type FakeFetch } from "../../test/fakeFetch";
import { flush, render } from "../../test/render";

let ff: FakeFetch | undefined;
beforeEach(() => {
  clearResourceCache();
  tokenStore.set("test-token");
  setEventsClient({ subscribe: () => () => {}, status: () => ({ connected: true, since: 0 }), close() {} });
});
afterEach(() => { ff?.restore(); tokenStore.set(""); });

const settings = (enabled = false) => ({
  enabled, source: "control", model: null, available: true, readiness: "installed",
  effective_rounds: 2, applies_to: "next_new_research",
  roles: { bull: "claude", bear: enabled ? "codex" : "claude" },
  usage: { provider: "codex", calls: 0, errors: 0, duration_ms: 0, input_tokens: null, output_tokens: null, cost_usd: null, subscription_utilization: null },
  last_error: null,
});

test("Codex participation can be enabled and disabled, persists server result, and explains next research scope", async () => {
  let enabled = false;
  ff = installFakeFetch({
    "GET /api/settings/codex-debate": () => settings(enabled),
    "PATCH /api/settings/codex-debate": (_url: URL, init?: RequestInit) => {
      enabled = (JSON.parse(String(init?.body)) as { enabled: boolean }).enabled;
      return settings(enabled);
    },
  });
  const { container } = render(<CodexDebate />);
  await flush();
  const toggle = () => container.querySelector('[role="switch"][aria-label="Codex 토론 참여"]') as HTMLButtonElement;
  expect(toggle()).not.toBeNull();
  expect(toggle().getAttribute("aria-checked")).toBe("false");
  expect(container.textContent).toContain("다음 새 분석부터");
  expect(container.textContent).toContain("로그인은 실행 시 확인");
  await act(async () => toggle().click());
  await flush();
  expect(toggle().getAttribute("aria-checked")).toBe("true");
  expect(container.textContent).toContain("1판은 Claude 강세 · Codex 약세, 2판은 Codex 강세 · Claude 약세");
  expect(container.textContent).toContain("사용률 미제공");
  expect(container.textContent).toContain("Codex 토론 호출이 실패하면 Claude가 양쪽 역할을 맡아 같은 분석을 한 번 자동 재시도합니다");
  expect(container.textContent).not.toContain("새 결정을 보류");
  await act(async () => toggle().click());
  await flush();
  expect(toggle().getAttribute("aria-checked")).toBe("false");
  expect(ff.calls.filter((c) => c.init?.method === "PATCH").map((c) => JSON.parse(String(c.init?.body)))).toEqual([{ enabled: true }, { enabled: false }]);
});

test("shows both lanes when cross debate is on", async () => {
  ff = installFakeFetch({
    "GET /api/settings/codex-debate": { ...settings(true), lanes: [{ lane: "a", bull: "claude", bear: "codex" }, { lane: "b", bull: "codex", bear: "claude" }], version: 2 },
  });
  const { container } = render(<CodexDebate />);
  await flush();
  expect(container.textContent).toContain("1판 Claude 강세 · Codex 약세");
  expect(container.textContent).toContain("2판 Codex 강세 · Claude 약세");
  expect(container.textContent).toContain("Codex 토론 호출이 실패하면 Claude가 양쪽 역할을 맡아 같은 분석을 한 번 자동 재시도합니다");
  expect(container.textContent).not.toContain("새 결정을 보류");
});

test("Codex failed save preserves disabled state and displays error without claiming success", async () => {
  ff = installFakeFetch({
    "GET /api/settings/codex-debate": settings(),
    "PATCH /api/settings/codex-debate": () => new Response(JSON.stringify({ detail: "설정을 저장하지 못했습니다" }), { status: 500 }),
  });
  const { container } = render(<CodexDebate />);
  await flush();
  const toggle = container.querySelector('[role="switch"]') as HTMLButtonElement;
  expect(toggle).not.toBeNull();
  await act(async () => toggle.click());
  await flush();
  expect(toggle.getAttribute("aria-checked")).toBe("false");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("설정을 저장하지 못했습니다");
});

test.each([["ok", "성공"], ["error", "실패"]])("shows latest completed Codex call %s separately from error history", async (status, label) => {
  ff = installFakeFetch({
    "GET /api/settings/codex-debate": {
      ...settings(true), last_error: "Codex 비정상 종료(exit=1)",
      last_call: { status, finished_at: "2026-11-07T01:05:01.000Z" },
    },
  });
  const { container } = render(<CodexDebate />);
  await flush();
  expect(container.textContent).toContain(`최근 완료된 Codex 토론 호출 ${label}`);
  expect(container.textContent).toContain("10:05");
  expect(container.textContent).toContain("최근 Codex 토론 오류");
  expect(container.textContent).toContain("Codex 비정상 종료(exit=1)");
});

test("토론 이력이 없어도 정책과 문서의 공용 사용량을 용도별로 표시한다", async () => {
  ff = installFakeFetch({
    "GET /api/settings/codex-debate": {
      ...settings(true), last_call: null,
      usage: { ...settings().usage, calls: 3, errors: 2, daily_call_cap: 8, by_purpose: {
        debate: { calls: 0, errors: 0, blocked: 0 },
        document: { calls: 1, errors: 0, blocked: 1 },
        policy: { calls: 2, errors: 1, blocked: 0 },
        unknown: { calls: 0, errors: 0, blocked: 0 },
      } },
    },
  });
  const { container } = render(<CodexDebate />);
  await flush();
  expect(container.textContent).toContain("완료된 Codex 토론 호출이 없습니다");
  expect(container.textContent).toContain("3 / 8회");
  const rows = Array.from(container.querySelectorAll("tbody tr"), r => Array.from(r.querySelectorAll("td"), c => c.textContent));
  expect(rows).toEqual([
    ["분석 토론", "0", "0", "0"],
    ["문서 분석", "1", "0", "1"],
    ["가상 정책 평가", "2", "1", "0"],
  ]);
  expect(container.textContent).toContain("호출 전 차단");
});
