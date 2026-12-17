import { act } from "react";
import { expect, test } from "vitest";
import { installFakeFetch } from "../../test/fakeFetch";
import { render, flush } from "../../test/render";
import { NewsFulltext } from "../data/NewsFulltext";

test("모든 출처의 본문 대기·완료와 근거를 열어 본다", async () => {
  const counts = { total: 6, waiting_body: 3, body_retry_scheduled: 1, body_no_retry: 2, done: 1, pending: 0, running: 0, failed: 2, analysis_retry_scheduled: 1, analysis_no_retry: 1 };
  const api = installFakeFetch({ "GET /api/news/fulltext": { since: "2026-11-26T05:35:00Z", counts: {
    ...counts, by_source: { google_rss: { ...counts, done: 0 }, naver: counts },
    body_reasons: { rate_limited: 1, headline_only: 2 }, analysis_reasons: { incomplete_evidence: 1, model_timeout: 1 }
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
    expect(view.container.textContent).toContain("본문 조회 예정 1건");
    expect(view.container.textContent).toContain("자동 본문 조회 없음 2건");
    expect(view.container.textContent).toContain("분석 재시도 예정 1건");
    expect(view.container.textContent).toContain("자동 분석 재시도 없음 1건");
    expect(view.container.textContent).toContain("원문 근거 검증 실패 1건");
    expect(view.container.textContent).toContain("모델 응답 시간 초과 1건");
    expect(view.container.textContent).toContain("마지막 문단에서 정정했다.");
  } finally { await view.unmount(); api.restore(); }
});
