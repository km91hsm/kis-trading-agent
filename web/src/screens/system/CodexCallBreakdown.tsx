import { Table, type Column } from "../../components/Table";
import type { CodexUsageResp } from "../../lib/usage";

type Breakdown = NonNullable<CodexUsageResp["usage"]["by_purpose"]>;
type Row = Breakdown["debate"] & { label: string };

const columns: Column<Row>[] = [
  { key: "label", label: "오늘 호출 용도", width: "34%" },
  { key: "calls", label: "호출 수", width: "20%", align: "num" },
  { key: "errors", label: "호출 중 오류", width: "23%", align: "num" },
  { key: "blocked", label: "호출 전 차단", width: "23%", align: "num" },
];

export function CodexCallBreakdown({ counts }: { counts?: Breakdown }) {
  if (!counts) return null;
  const rows = [
    { label: "분석 토론", ...counts.debate },
    { label: "문서 분석", ...counts.document },
    { label: "가상 정책 평가", ...counts.policy },
  ];
  if (counts.unknown?.calls || counts.unknown?.blocked) {
    rows.push({ label: "용도 미확인", ...counts.unknown });
  }
  return <>
    <Table columns={columns} rows={rows} rowKey={row => row.label} />
    <p className="perf-note">모든 용도가 하루 호출 제한을 공유합니다. 호출 전에 차단된 건은 한도를 쓰지 않습니다.</p>
  </>;
}
