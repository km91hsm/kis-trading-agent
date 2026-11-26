// 문서별 전문 분석을 선택하고 각 근거가 인용한 PDF 페이지를 연다.
import { useState } from "react";
import { useResource } from "../../lib/hooks";

const KINDS = { outlook: "시장 전망", sector: "업종", ticker: "종목", metric: "핵심 수치", risk: "위험·반대 근거" };
type DocumentRef = { report_date: string; sha256: string; page_count: number };
type Finding = { kind: keyof typeof KINDS; text: string; tickers: string[]; pages: number[] };
type Library = {
  enabled: boolean;
  local_pdf: boolean;
  original_available: boolean;
  counts: { total: number; done: number; pending: number; running: number; failed: number };
  documents: DocumentRef[];
  selected: (DocumentRef & { findings: Finding[] }) | null;
};

export function ReportLibrary() {
  const [open, setOpen] = useState(false);
  const [sha, setSha] = useState("");
  const { data, error, reload } = useResource<Library>(
    "/system/saveticker/reports", sha ? { sha256: sha } : undefined, ["daemon", "runs"], { enabled: open },
  );
  const doc = data?.selected;
  return <details className="sys-details" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>PDF 전문 분석</summary>
    {open && error && <p role="alert">{error.message} <button type="button" className="btn" onClick={reload}>다시 조회</button></p>}
    {open && !data && !error && <p>분석 기록을 불러오는 중입니다.</p>}
    {open && data && <>
      <p>자동 분석 {data.enabled ? "켜짐" : "꺼짐"} · 보관 {data.counts.total} · 완료 {data.counts.done} ·
        대기 {data.counts.pending} · 분석 중 {data.counts.running} · 실패 {data.counts.failed}</p>
      {data.documents.length > 0 && <label>리포트 날짜{" "}
        <select value={doc?.sha256 ?? ""} onChange={(ev) => setSha(ev.target.value)}>
          {!doc && <option value="">리포트를 선택하세요</option>}
          {data.documents.map((d) => <option key={d.sha256} value={d.sha256}>
            {d.report_date} · {d.page_count}쪽
          </option>)}
        </select>
      </label>}
      {doc && !data.original_available && <p>이 문서의 원본 PDF는 현재 보관함에 없습니다.</p>}
      {doc && <ul className="report-findings">{doc.findings.map((f, i) => <li key={i}>
        <strong>{KINDS[f.kind]}</strong> {f.tickers.join(" · ")} {f.text}{" "}
        {f.pages.map((p) => data.local_pdf && data.original_available
          ? <a key={p} href={`/api/system/saveticker/reports/${doc.sha256}/pdf#page=${p}`} target="_blank" rel="noreferrer">{p}쪽</a>
          : <span key={p}>{p}쪽 </span>)}
      </li>)}</ul>}
    </>}
  </details>;
}
