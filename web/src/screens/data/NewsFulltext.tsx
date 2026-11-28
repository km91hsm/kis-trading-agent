import { useState } from "react";
import { fmtWhen } from "../../lib/format";
import { useResource } from "../../lib/hooks";

const sourceNames: Record<string, string> = { saveticker: "세이브티커", naver: "네이버 뉴스", google_rss: "구글 뉴스" };
const reasons: Record<string, string> = {
  headline_only: "제목 전용 속보", missing_url: "원문 링크 없음", aggregator_link: "발행처 링크 미제공",
  robots_denied: "발행처 수집 제한", access_denied: "접근 제한", paywall: "구독 필요",
  unsafe_url: "지원하지 않는 주소", not_found: "원문 삭제", partial_body: "일부 본문만 제공",
  rate_limited: "요청 빈도 제한", body_unavailable: "기사 본문 미확인", unsupported_type: "지원하지 않는 문서 형식",
  unreadable_body: "본문 문자 판독 불가", no_evidence: "기사 본문 근거 없음",
  body_too_large: "원문 크기 제한", redirect_error: "원문 주소 이동 오류",
  timeout: "응답 지연", network_error: "연결 오류", http_error: "발행처 응답 오류",
};
const analysisReasons: Record<string, string> = {
  incomplete_evidence: "원문 근거 검증 실패", model_timeout: "모델 응답 시간 초과",
  model_output_invalid: "모델 응답 형식 오류", model_budget: "분석 호출 한도",
  model_rate_limit: "모델 호출 빈도 제한", model_quota: "모델 사용 한도", model_connection: "모델 연결 오류",
  model_auth: "모델 인증 오류", model_permission: "모델 접근 제한", model_missing: "분석 도구 없음",
  model_unavailable: "모델 사용 불가", cancelled: "분석 중단",
};
type Count = { total: number; done: number; waiting_body: number; pending: number; failed: number; running: number };
type Article = { sha256: string; item_id: string; title: string; publisher: string; url: string | null; analyzed_at: string;
  findings: { kind: "summary" | "impact" | "risk"; text: string; evidence: string[] }[] };
type Response = { local_body?: boolean; since: string | null; counts: (Count & {
    body_retry_scheduled: number; body_no_retry: number; analysis_retry_scheduled: number; analysis_no_retry: number;
    analysis_reasons: Record<string, number>; by_source: Record<string,Count>; body_reasons: Record<string,number> }) | null; items: Article[] };
const categories = { summary: "요약", impact: "영향", risk: "위험" };

export function NewsFulltext({ market, ticker }: {market: string; ticker?: string}) {
  const [open, setOpen] = useState(false);
  const { data, error, reload } = useResource<Response>("/news/fulltext", { market, ...(ticker ? {ticker} : {}) },
    ["news", "daemon"], { enabled: open });
  return <details className="sys-details" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>기사 전문 분석</summary>
    {open && error && <p role="alert">{error.message} <button type="button" className="btn" onClick={reload}>다시 조회</button></p>}
    {open && !error && !data && <p>기사 분석 기록을 불러오는 중입니다.</p>}
    {open && data && (data.since && data.counts ? <>
      <p>{fmtWhen(data.since)}부터 새로 수집한 전체 시장 기사 {data.counts.total}건 · 분석 완료 {data.counts.done}건</p>
      <table className="data-table"><thead><tr>{["출처", "수집", "본문 미확보", "분석 대기", "분석 중", "완료", "분석 실패"].map(value => <th key={value}>{value}</th>)}</tr></thead>
        <tbody>{Array.from(new Set([...Object.keys(sourceNames), ...Object.keys(data.counts.by_source)])).map(key => {
          const c = data.counts?.by_source[key];
          return <tr key={key}><th scope="row">{sourceNames[key] ?? key}</th>
            {[c?.total, c?.waiting_body, c?.pending, c?.running, c?.done, c?.failed].map((n,i) => <td key={i}>{n ?? 0}</td>)}</tr>;
        })}</tbody></table>
      {data.counts.waiting_body > 0 && <p>본문 조회 예정 {data.counts.body_retry_scheduled}건 · 자동 본문 조회 없음 {data.counts.body_no_retry}건</p>}
      {Object.keys(data.counts.body_reasons).length > 0 && <p>본문 미확보 사유 · {Object.entries(data.counts.body_reasons)
        .map(([key,n]) => `${reasons[key] ?? "본문 미확보"} ${n}건`).join(" · ")}</p>}
      {data.counts.failed > 0 && <>
        <p>분석 재시도 예정 {data.counts.analysis_retry_scheduled}건 · 자동 분석 재시도 없음 {data.counts.analysis_no_retry}건</p>
        <p>분석 실패 사유 · {Object.entries(data.counts.analysis_reasons)
          .map(([key,n]) => `${analysisReasons[key] ?? "분석 오류"} ${n}건`).join(" · ")}</p>
      </>}
      <h4>{market === "KR" ? "국내" : "미국"}{ticker ? ` · ${ticker}` : ""} 최근 분석 기사</h4>
      {data.items.length === 0 && <p>조회 조건에 맞는 분석 완료 기사가 없습니다.</p>}
      {data.items.map(item => <details key={item.item_id}>
        <summary>{item.title} · {item.publisher}</summary>
        <p>{fmtWhen(item.analyzed_at)} 분석 {data.local_body && <a href={`/api/news/fulltext/${item.sha256}/body`} target="_blank" rel="noreferrer">분석에 쓴 전문</a>} {item.url && <a href={item.url} target="_blank" rel="noreferrer">발행처 기사</a>}</p>
        {item.findings.map((f,i) => <div key={i}><p><strong>{categories[f.kind]}</strong> {f.text}</p>
          {f.evidence.map((quote,j) => <blockquote key={j}>{quote}</blockquote>)}</div>)}
      </details>)}
    </> : <p>기사 전문 분석이 꺼져 있습니다.</p>)}
  </details>;
}
