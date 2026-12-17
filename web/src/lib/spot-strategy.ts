/** 주문 설정과 가상 비교, 조작 이력에서 같은 정책을 같은 이름으로 표시한다. */
export function strategyName(id: string): string {
  if (id === "legacy") return "기존 정책";
  const match = /^(auto|(?:short|mid)-(?:half|flat))-(5|10)-(pass|force)$/.exec(id);
  if (!match) return "선택 확인 필요";
  const [, plan, cap, mode] = match;
  const hold = mode === "force" ? "조건부 편입" : "관망 시 현금";
  if (plan === "auto") return `AI 자동 · 상한 ${cap}% · ${hold}`;
  const period = plan.startsWith("short") ? "단기" : "중기";
  const risk = plan.endsWith("half") ? "위험 시 절반" : "시장 무관";
  return `${period} · ${risk} · ${cap}% · ${hold}`;
}
