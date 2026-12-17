import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Chip } from "../../components/Chip";
import { Confirm } from "../../components/Confirm";
import { Table, type Column } from "../../components/Table";
import { WriteAuthNotice, useWriteAuth } from "../../components/WriteAuthNotice";
import { ApiError, errorText, patchJson } from "../../lib/api";
import { termLabel } from "../../lib/glossary";
import { useResource } from "../../lib/hooks";
import type { UsageResp } from "../../lib/usage";
import { strategyName } from "../../lib/spot-strategy";
import { body } from "../performance/ResourceView";
import { marketName, policyTime, type RiskMarket } from "./risk-policy";
import "./spot-strategy.css";

type Selection = {
  account_id: string; market: string; env: "paper" | "real"; mode: string | null;
  strategy: string; revision: string; changed_at: string | null;
  reason: string | null; blocker: string | null;
};
type Settings = { trial_enabled: boolean; paused: boolean | null; selections: Selection[] };
const endpoint = "/settings/spot-strategy";
const keyOf = (r: Selection) => r.market + ":" + r.account_id;
const target = (r: Selection) => r.account_id + " " + marketName(r.market);
const compare = (r: Selection) => "/performance/analysis?" +
  new URLSearchParams({ account_id: r.account_id, market: r.market }) + "#shadow";
const kinds = { legacy: "기존 정책", auto: "AI 자동", manual: "직접 선택" };

function Editor({ row, enabled, onClose, onSaved, reload }: {
  row: Selection; enabled: boolean; onClose(): void; onSaved(): void; reload(): void;
}) {
  const auth = useWriteAuth();
  const heading = useRef<HTMLHeadingElement>(null);
  const [period, risk, limit, mode] = row.strategy.split("-");
  const auto = period === "auto";
  const direct = ["short", "mid"].includes(period);
  const [kind, setKind] = useState<keyof typeof kinds>(!enabled ? "legacy" : direct ? "manual" : "auto");
  const [horizon, setHorizon] = useState(direct ? period : "short");
  const [sizing, setSizing] = useState(direct ? risk : "half");
  const [cap, setCap] = useState(auto ? risk : direct ? limit : "5");
  const [hold, setHold] = useState(auto ? limit : direct ? mode : "pass");
  const [reason, setReason] = useState("");
  const [dialog, setDialog] = useState(false);
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => { heading.current?.focus(); }, []);

  const choice = kind === "legacy" ? kind :
    [kind === "auto" ? "auto" : horizon + "-" + sizing, cap, hold].join("-");
  const force = kind !== "legacy" && hold === "force";
  const ready = auth && !busy && choice !== row.strategy && !!reason.trim() && (kind === "legacy" || enabled);
  const save = async (confirm?: string) => {
    if (!ready || (force && !consent)) return;
    setDialog(false); setBusy(true); setError("");
    try {
      await patchJson(`${endpoint}/${encodeURIComponent(row.account_id)}/${row.market}`, {
        strategy: choice, expected_revision: row.revision, reason: reason.trim(), allow_force: force && consent, confirm,
      });
      onSaved();
    } catch (e) {
      setError(errorText(e));
      if (e instanceof ApiError && e.status === 409) reload();
    } finally { setBusy(false); }
  };

  return <div className="strategy-editor" aria-busy={busy}>
    <h4 ref={heading} tabIndex={-1}>{target(row)} · {termLabel("env." + row.env)} 정책 변경</h4>
    <div className="segment" role="group" aria-label="운용 방식">
      {(Object.keys(kinds) as (keyof typeof kinds)[]).map(k =>
        <button key={k} type="button" className="segment-btn" aria-pressed={k === kind}
          disabled={busy || !auth || (!enabled && k !== "legacy")}
          onClick={() => {
            if (k !== kind) {
              setCap(k === "auto" && auto ? risk : k === "manual" && direct ? limit : "5");
              setHold(k === "auto" && auto ? limit : k === "manual" && direct ? mode : "pass");
              setKind(k);
              setError("");
            }
          }}>{kinds[k]}</button>)}
    </div>
    {kind === "legacy" ? <p>다음 일반 현물 분석부터 기존 국면·시장 판단과 매수 정책을 따릅니다.</p> : <>
      {kind === "auto"
        ? <p>매일 장전에 AI가 단기(5거래일) 또는 중기(20거래일), 위험 시 비중 축소 여부, 종목당 5% 또는 10%, 관망 방식을 고릅니다. AI 선택과 아래 한도 중 더 엄격한 조건을 적용합니다. 유효한 선택이 없으면 매수하지 않습니다.</p>
        : <p>고급 설정입니다. 기간과 시장 위험 대응을 직접 고정하고 해당 기간의 AI 종목 판단을 사용합니다.</p>}
      <div className="strategy-options">
        {kind === "manual" && <>
          <label>보유 기간<select aria-label="보유 기간" disabled={busy} value={horizon} onChange={e => setHorizon(e.target.value)}>
            <option value="short">단기 · 5거래일</option><option value="mid">중기 · 20거래일</option>
          </select></label>
          <label>시장 위험<select aria-label="시장 위험" disabled={busy} value={sizing} onChange={e => setSizing(e.target.value)}>
            <option value="half">위험 시 절반</option><option value="flat">시장 무관 · 비중 유지</option>
          </select></label>
        </>}
        <label>종목당 상한<select aria-label="종목당 상한" disabled={busy} value={cap} onChange={e => setCap(e.target.value)}>
          <option value="5">5% · 총 10% 이내</option><option value="10">10% · 총 20% 이내</option>
        </select></label>
        <label>전원 관망 시<select aria-label="전원 관망 시" disabled={busy} value={hold} onChange={e => setHold(e.target.value)}>
          <option value="pass">현금 유지</option><option value="force">1위 조건부 편입 허용</option>
        </select></label>
      </div>
      <p className="risk-policy-note">최대 2종목입니다. {kind === "auto" || sizing === "half"
        ? "‘위험 시 절반’은 최근 5거래일간 하락한 종목이 70% 이상이면 신규 비중을 절반으로 줄입니다. " : ""}
        기존 정책의 자동 하락장 차단과 시장 AI 제한은 적용하지 않습니다. 수동 리스크 OFF와 계좌 위험 한도는 유지합니다.</p>
      <p className="risk-policy-note">기존 보유분과 미체결 매수도 한도에 포함합니다. 한도가 차면 새로 매수하지 않습니다. 전환 전 보유분에는 기존 손절을 유지하며 기존 정책의 판단 매도는 중단합니다.</p>
      <p className="risk-policy-note">저장 이후 생성된 신호만 사용합니다. 정규장 마지막 15분 동안 종목별로 지정가 주문을 한 번 시도합니다. 종가 체결은 보장되지 않습니다. 단순 만기는 승인과 일시정지 설정을 따릅니다. 손절은 일시정지 중에도 작동합니다.</p>
    </>}
    <label>변경 사유 (필수)<textarea rows={2} maxLength={500} required disabled={busy}
      value={reason} onChange={e => setReason(e.target.value)} /></label>
    <div className="risk-policy-actions">
      <button type="button" className="btn" disabled={busy} onClick={onClose}>취소</button>
      <button type="button" className="btn btn-primary" disabled={!ready}
        onClick={() => { setConsent(false); setDialog(true); }}>{busy ? "저장 중…" : "변경 내용 확인"}</button>
    </div>
    {error && <p role="alert" className="risk-policy-error">{error}</p>}
    <Confirm open={dialog} title={target(row) + " 현물 정책 변경"}
      live={row.env === "real" ? { accountId: row.account_id } : undefined}
      confirmDisabled={!ready || (force && !consent)}
      onConfirm={confirm => void save(confirm)} onClose={() => setDialog(false)}
      body={<div className="strategy-review">
        <p>{strategyName(row.strategy)} → <strong>{strategyName(choice)}</strong></p>
        <p>변경 사유 · {reason.trim()}</p>
        <p>저장만으로 주문이 나가지는 않습니다. 현재 주문 모드({row.mode ? termLabel("mode." + row.mode) : "확인 필요"})와 일시정지를 유지합니다. 자동 모드에서는 이후 조건을 충족하면 추가 승인 없이 주문이 나갈 수 있습니다. 기존 보유분은 강제로 매도하지 않고 위험 청산을 유지합니다.</p>
        {force && <label><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)} />
          모든 후보가 관망이어도 안전 검사를 통과한 1위 종목을 매수할 수 있음에 동의합니다.</label>}
      </div>} />
  </div>;
}

export function SpotStrategy({ markets }: { markets?: RiskMarket[] }) {
  const throttle = useResource<UsageResp>("/system/usage", undefined, ["usage"]).data?.throttle;
  const resource = useResource<Settings>(endpoint, undefined, ["accounts", "control", "approvals", "orders"]);
  const auth = useWriteAuth();
  const [editing, setEditing] = useState<Selection | null>(null);
  const [saved, setSaved] = useState("");
  const trigger = useRef<HTMLButtonElement | null>(null);
  const close = () => { setEditing(null); trigger.current?.focus(); };

  return <div className="spot-strategy">
    <h3>계좌별 현물 매매 정책</h3>
    <p>계좌와 시장마다 선택한 정책 하나만 일반 현물 주문에 사용합니다. AI 자동을 고르면 장전에 매일 전략을 선택합니다. 가상 비교는 계좌 설정과 독립적으로 진행됩니다.</p>
    {body(resource, "계좌별 매매 정책", data => {
      const current = editing && data.selections.find(r => keyOf(r) === keyOf(editing));
      const stale = !current || current.revision !== editing?.revision || current.env !== editing?.env ||
        current.mode !== editing?.mode || !!current.blocker;
      const columns: Column<Selection>[] = [
        { key: "account_id", label: "계좌", width: "17%", long: true },
        { key: "env", label: "구분", width: "9%", align: "chip", render: r =>
          <Chip tone={r.env === "real" ? "live" : "muted"}>{termLabel("env." + r.env)}</Chip> },
        { key: "market", label: "시장", width: "9%", align: "chip", render: r => marketName(r.market) },
        { key: "mode", label: "주문 모드", width: "11%", render: r => r.mode ? termLabel("mode." + r.mode) : "확인 필요" },
        { key: "strategy", label: "현재 선택", width: "33%", render: r => {
          const risk = markets?.find(m => m.market === r.market);
          return <div className="strategy-selected">
            <strong>{strategyName(r.strategy)}</strong>
            {r.changed_at && <small>{policyTime(r.changed_at, r.market)} · {r.reason}</small>}
            {r.strategy === "invalid" && <span>저장값과 계좌 정보를 확인하고 정책을 다시 선택하세요.</span>}
            {risk?.policy.mode === "RISK_OFF" && <span>수동 리스크 OFF로 매수 차단</span>}
            {r.strategy === "legacy" && risk?.policy.mode !== "RISK_OFF" && risk?.effective.entry === "blocked" && <span>기존 정책으로 매수 차단</span>}
            {r.strategy === "legacy" && risk?.effective.entry === "unknown" && <span>시장 자료 확인 전 매수 보류</span>}
            {r.strategy !== "legacy" && !data.trial_enabled && <span>가상 평가가 꺼져 신규 매수 중단</span>}
            {r.blocker && <span>{r.blocker}</span>}
          </div>;
        } },
        { key: "actions", label: "정책 관리", width: "21%", action: true, render: r =>
          <div className="strategy-actions">
            <button className="btn" type="button" aria-label={target(r) + " 정책 변경"}
              disabled={!auth || !!r.blocker || (!!editing && keyOf(editing) !== keyOf(r))}
              onClick={e => { trigger.current = e.currentTarget; setSaved(""); setEditing(r); }}>변경</button>
            <Link to={compare(r)} aria-label={target(r) + " 가상 비교"}>가상 비교</Link>
          </div> },
      ];
      return <>
        <WriteAuthNotice available={auth} />
        {data.trial_enabled && throttle?.enabled && (throttle.state === "soft" || throttle.state === "hard") &&
          <p className="strategy-caution"><strong>새 장전 분석 보류</strong> · {throttle.reason} <br />
            오늘 완료된 판단은 유지됩니다. 유효한 판단이 없으면 신규 정책은 매수하지 않습니다.</p>}
        {data.paused && <p className="strategy-caution">전체 자동매매가 일시정지 상태입니다.</p>}
        {!data.trial_enabled && <p className="strategy-caution">가상 평가가 꺼져 있어 신규 정책을 선택할 수 없습니다. 설정 파일의 <code>policy_trial.enabled</code>를 켜면 장전 평가에 AI 구독 사용량이 발생합니다.</p>}
        <Table columns={columns} rows={data.selections} rowKey={keyOf} empty="운영 중인 현물 계좌가 없습니다." />
        {editing && (stale ? <div role="alert">정책이나 주문 모드·상태가 바뀌었습니다. 목록에서 다시 확인하세요. <button className="btn" type="button" onClick={close}>닫기</button></div> :
          <Editor row={editing} enabled={data.trial_enabled} onClose={close} reload={resource.reload}
            onSaved={() => { setSaved(target(editing) + " 정책을 저장했습니다."); close(); resource.reload(); }} />)}
        {saved && <p className="risk-policy-success" role="status">{saved}</p>}
      </>;
    })}
  </div>;
}
