import { act } from "react";
import { expect, test } from "vitest";
import { installFakeFetch } from "../../test/fakeFetch";
import { render, flush } from "../../test/render";
import { NewsFulltext } from "../data/NewsFulltext";

test("모든 출처의 본문 대기·완료와 근거를 열어 본다", async () => {
  const counts = { total: 2, waiting_body: 1, done: 1, pending: 0, running: 0, failed: 0 };
  const api = installFakeFetch({ "GET /api/news/fulltext": { since: "2026-11-26T05:35:00Z", counts: {
    ...counts, by_source: { google_rss: { ...counts, done: 0 }, naver: counts },
    body_reasons: { rate_limited: 1 }
  }, items: [{ item_id: "one", title: "합성 뉴스", publisher: "테스트", url: "https://example.org/a",
    analyzed_at: "2026-11-26T05:55:00Z", findings: [{ kind: "summary", text: "마지막 문단에서 정정했다.", evidence: ["정정했다."] }] }] }});
  const view = await render(<NewsFulltext market="KR" />);
  try {
    const panel = view.container.querySelector("details")!;
    await act(async () => { panel.open = true; panel.dispatchEvent(new Event("toggle")); });
    await flush();
    expect(view.container.textContent).toContain("구글 뉴스");
    expect(view.container.textContent).toContain("네이버 뉴스");
    expect(view.container.textContent).toContain("요청 빈도 제한");
    expect(view.container.textContent).toContain("마지막 문단에서 정정했다.");
  } finally { await view.unmount(); api.restore(); }
});
