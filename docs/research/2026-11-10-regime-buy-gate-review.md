# 국면과 신규 매수 제한 검토

2026-11-10 현재 소스 기준. 운영 계좌 정보는 포함하지 않는다.

- 기본 국면은 200일선 하회, 20거래일 수익률 −5% 이하, 연환산 변동성 25% 이상의 신호 중 2개가 켜지면 bear다. [설정](../../src/trader/features/regime/settings.py#L47), [계산](../../src/trader/features/regime/regime.py#L77)
- 200일선 하회는 필수조건이 아니다. 모멘텀과 변동성만으로도 bear가 될 수 있다. [분류](../../src/trader/features/regime/regime.py#L111)
- 외인 수급과 전략가 신호도 설정에 따라 합산하지만 기본값은 모두 꺼져 있다. [설정](../../src/trader/features/regime/settings.py#L49)
- bear에서 벗어나는 원시 판정이 기본 5회 이어져야 국면이 해제된다. 같은 asof 갱신은 중복 누적하지 않지만 누락된 운영일을 별도로 검증하지 않는다. [전이](../../src/trader/features/regime/regime.py#L121), [저장](../../src/trader/features/regime/regime.py#L184)
- bear이며 전략가의 양의 기울기가 없으면 일반 신규·추가 매수를 거부한다. [게이트](../../src/trader/features/spot/rules.py#L319)
- 오늘 전략가가 RISK_ON이고 확신이 기준 이상이면 종목당 최대 10%, 최대 2종목 한도로 조건부 허용한다. 다른 위험 제한도 통과해야 한다. [기울기와 한도](../../src/trader/features/spot/stance.py#L48)
- AI 지침도 이 제한을 알고 HOLD를 선택하도록 한다. 따라서 HOLD 기록만으로 매수 후보가 실제 게이트에서 거절됐다고 해석하면 안 된다. [지침](../../src/trader/features/spot/agents/trader.md#L19)
- 평가: 규칙에 맞는 국면 분류와 그 매수 제한의 수익성은 별도 문제다. 전종목 제한의 효과는 약세장 손실 감소와 반등 기회 손실을 함께 비교해야 한다.
