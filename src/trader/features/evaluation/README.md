# evaluation

## 책임

- 원장 v13: `memory_entries`(결정별 메모리·결과·반성)·`calibration_runs`·`shadow_portfolios`·`rl_shadow`.
- `memory/vector.py`(12차원 상황 벡터·코사인)·`memory/store.py`(3층 반감기 검색·승격·정리·서킷브레이커).
- 스키마: `schemas.py`(`Reflection`·`CalibrationReport` 등).
- 제어 플래그: `memory_breaker[:<market>]`, `vix_last`.

## 설정

- `settings.yaml` `memory`(`half_lives`·`warmup`·`drawdown_stop_pct`·`vix_spike_pct`·`top_k`).
- `schedule.yaml` `reflect`·`daily_report`·`paper_review`·`rl_train`.

## 웹 (`routes.py`·`analytics_routes.py`)

- `GET /accounts/{id}/tax-lots?market=&year=&format=csv`(옛 `portfolio.lots_router`, 표시 전용). 현물 계좌만(그 외 404).
- 「성과」(`analytics_routes.py`, 모양은 `analytics_view.py`, 토큰 없음): `GET /analytics/performance?account_id=&market=&days=`(옛 `/performance`, `cached_report` — 입력 버전에 `account_nav`/`fo_nav_snapshot` 을 더했다: 새 원장은 NAV 를 positions_snapshot 이 아니라 그쪽에 둔다)·`/analytics/performance/compare?days=`(계좌·**시장**마다 한 행 `{account_id, env, lane, market, currency, metrics|null}`; lane 은 asset fo → fo, 그 외 spot — 단타 계좌는 여기서 구분할 수 없어 spot 으로 보인다; NAV 이력이 없으면 `metrics: null`)·`/analytics/shadow?market=`·`/analytics/calibration?limit=`(`calibration_runs` 최근 — 첫 독자)·`/analytics/memory?q=&limit=1..200`(q = 종목: 그 종목의 최근 엔트리 상황 벡터·시장으로 `store.retrieve`, 없으면 최근 엔트리; 상황 벡터는 내보내지 않는다)·`/analytics/rl/experiments[/{version}]`·`/rl/shadow`·`/rl/report`(옛 `rl.py`). 계좌는 `ports["accounts"]`(현물 + 파생, 모르면 400).
- SSE `market_views`·`shadow`·`memory`(옛 `sse.py` `_q` 지문, noisy 아님). nav `performance/performance-overview`(성과)·`performance/memory`(복기).
- 웹 알려진 차이: nav id 는 플랜의 `overview` 가 아니라 `performance-overview`(accounts 가 `overview` 를 가져 전역 유일 규칙, T11-R4). 비교 행은 (계좌, 시장)마다(T11-R5). `/analytics/memory` 의 `q` 는 종목 코드다(자유 텍스트 검색 없음, T11-R6). 스펙 §2.5 의 `/rl/*` 는 `/analytics/rl/*` 이고 `/ml/*` 는 ml 기능이 그대로 `/ml/models` 로 낸다.

## 알려진 차이

- A3: `memory_entries` 에 `realized_return`·`alpha_vs_benchmark` 컬럼이 없다(스펙 §2.4). 성숙은 `fill_outcome` 한 가지 시그니처.
- A1/A2: RL 사이저는 evaluation `rl/`(ml→evaluation 순환 방지), 레인 접점은 `ports["evaluation"]`(`EvaluationPort`) 하나. 옛 `ml/rl` 과 `trader rl` 은 없다.
- RL pickle 클래스 경로는 `trader.features.evaluation.rl.policy.LinearPolicy` 다. 옛 `state/models/rl_sizer/*` 는 로드되지 않으니 `trader evaluation rl train` 으로 다시 학습한다. 승격·강등(`rl promote|demote`)은 사용자만.
- A5: `round_trip_bp` 는 커널 `execution/costs.py` 로 승격(M7 `ROUND_TRIP_BP` 중복 해소). A6: `MonitorContext.close_table` 주입이 살아 있다.
- A7: `features_snapshot` 06:30 cron 을 유지하고 reflect 도 다시 스냅샷한다(중복 스냅샷). A8: `retention.prune` 은 reflect 에 없다 — M12 에서 커널 내장 cron 잡 `retention`(17:20 KST, `ops.retention_days`)으로 해소(P5), fills 선동기화 없음.
- A10(M12 해소, P13): `usage_probe` 는 커널 내장 잡이고 간격은 `JobSpec.interval_from` 으로 설정 `llm.usage_probe.interval_min`×60 초를 따른다. A13(M12 해소, P8): 최상위 별칭은 두지 않는다 — CLI 는 `trader evaluation …` 만, 정본은 CLAUDE.md 명령표. A15: `test_performance_fo` 6건과 fo `nav_series` 는 M10 에서 해소 — `nav_series(asset="fo")` 가 `fo_nav_snapshot`(NAV 있는 행, 마지막 날짜 기준 `days`, 평일만)을 raw SQL 로 읽는다(레인 테이블 읽기는 허용, import 아님). `views.account_summary` 의존 2건은 이식하지 않았다(M11).
- `quick.ask_json` 은 `agents.with_schema` 를 재사용한다(T2-R1; md 가 스키마를 이미 품으면 덧붙이지 않는다). `readiness.interval_kinds_of` 는 interval 잡의 `kind` 를 모은다(T9-R2, T9-R1 을 뒤집음; 데몬은 `runs.kind=job.kind` 로 쓰고 `runs_kind="monitor"` 세션은 없다). 대상은 discover 된 기능 + 커널 `QUEUE_FEATURE`·`BUILTIN_FEATURE`.
- `store.held_at` 은 `account_nav` 만 있는 날을 "보유 없음"으로 본다. 집행 브레이커는 계좌 자신의 30일 NAV 를 쓴다(옛 paper 합산 아님; paper 계좌가 둘 이상이면 마지막 것이 이긴다).
- `convergence_rate` 는 판(lane) 단위로 센다 — 표본 정의 `metrics.CONVERGENCE_DEFINITION`(판(강세·약세 한 쌍) 단위, 4인 교차 토론 결정은 표본 2개), 성과 API 필드 `convergence_definition`. 조인은 `debate_turns.decision_date`, `signal_hits`/`pending` 은 `analyst_reports.decision_date` 와 조인한다. `open_window._exchanges` 는 spot 소유 `ticker_exchanges` 테이블을 SQL 로 읽는다.
- `ports._decided_at` 은 US 백필(운영일이 지금이 아닐 때)에도 `MARKET_CLOSE["KR"]`(15:30 KST)를 쓴다 — 플랜 Task 5 결정(Ruling F2).
- 미국 일일 리포트(16:20 ET)는 07:10 KST `fills_sync` 보다 먼저 돌아 `realized_5d` 가 하루 늦을 수 있다.
- health(M12): 영역 `evaluation` 하나 — `evaluation.calibration_review`(watch: `ml.yaml calibration.enabled` 가 켜져 있고 만기 결정이 `calibration.min_decisions` 에 닿았는데 `inject` 가 꺼져 있음). 보정이 꺼져 있으면 빈 결과, 설정·원장 읽기 실패는 러너가 `evaluation.error` warning 으로 격리한다.
- status(M12): `/status`·STATUS.md 절 「성과」(계좌×시장 최근 30일 수익률·MDD + RL 사이저 줄)·「결정 분포(N일)」(빈 데이터면 생략).
- 옛 `metrics.pending_approvals/account_stance/stance_by_market` 은 이식하지 않는다 — 상태 절은 커널 `execution.ledger.pending_approvals` 와 spot `stance.decide` 를 쓴다(M12 T7).
- `theme.mature`/`mature_views` 는 reflect 가 부른다(M6 이연 회수).

### 보존한 옛 결함 (고치지 않음)

- `fill_outcome` 를 이미 채점된 항목에 다시 부르면 재승격(재채점)된다 — 옛 동작 그대로. 같은 항목에 반복 호출하지 않는다.
- `cash_effect` 는 `x.partial` 을 보지 않는다(`y.partial = 0` 만 거른다) — 옛 동작. `partial` 은 유예(14일) 뒤에도 종가가 없어 남은 비중으로 재정규화한 행 표시로 체결과는 관계없고, x 는 `weights_json='{}'`(현금일)이라 `x.partial` 은 항상 0이므로 실질 효과는 없다.
- `calibration_runs` 는 기록만 하고 읽는 곳이 없다(write-only) — 이력 확인은 DB 를 직접 조회한다.
- `_paper_days` 는 창이 무제한이다(전 기간 페이퍼 일수) — 오래된 계정은 readiness 일수 기준이 쉽게 충족된다.
- `build_calibration` 의 `calibration_runs` KST 하루 1행 upsert 는 마지막 행(`ORDER BY id DESC LIMIT 1`)만 비교한다 — 시계가 거꾸로 가거나 행이 수동으로 끼어들면 같은 날 2행이 생긴다(CSV 입력은 없다).
- `store.matured_count` 는 시장 구분 없이 센다 — US 워밍업이 KR 만기 엔트리로 채워질 수 있다(옛 동작, Ruling F1).

### 이 플랜이 고치거나 바꾼 것

- A4: `shadow_portfolios.def_version` 은 NOT NULL 이라 옛 legacy NULL 행 테스트 절반은 이식하지 않았다(`record` 가 `DEF_VERSION` 을 쓰는 단언만).
- A11: `readiness.check` 는 interval 잡 종류를 하드코딩하지 않고 `interval_kinds_of(features)` 로 받는다(옛 `INTERVAL_KIND_SQL` 대체). 보정 설정은 `calibration` 인자로 받는다.
- A12: `memory_context` 의 `latest_row` 는 `asof=당일` 로 통일(옛은 asof 없이 최신 행이라 기록·질의 벡터 피처 날짜가 달랐다). `ReflectParams.market` 이 주어지면 그 시장만 복기한다(옛은 무시).
- A14: `metrics.decision_distribution`·`convergence_rate` 는 evaluation `metrics.py` 소유(`kernel.session.debate.CONVERGENCE_GAP` 사용). 옛 `metrics.pending_approvals`·`account_stance`·`stance_by_market` 는 M11 웹에서.

## 종목 선정과 가상 장부 v1

- `policy_signal.py`는 완성 일봉과 편입 이력만 사용한다. 거래대금은 종가×거래량으로 근사한다.
  20일 평균 하위 30%를 제외한다. 단기는 직전 5종가를 모두 넘고 거래대금이 이전 20일 중앙값을
  초과한 증가 배수 상위 5개, 중기는 20일 수익률이 양수인 상위 5개다. 동률은 종목 코드 순이다.
  장 전에는 최근 21개 거래일 중 투자 대상의 누락 봉만 시세 클라이언트로 확인한다. 같은 기간의 수정주가가
  일치하는 경우만 가상 장부에 반영한다. 기준일 가격이 그대로인 보완분은 다음 작업에서 재사용한다.
  장 전의 필수 일봉이 부족해 비교 자체가 불가능하면 실패로 남긴다. 과거 정량 재생은 저장된 피처만 읽는다.
  신호일 ATR(14)과 유효한 가격이 있어야 한다. 시장 폭은 유동성 필터 전 5일 수익률을 계산할 수 있는 종목 기준이다.
- `policy_ai.py`와 `policy_trial.py`가 장 전 전용 세션을 처리한다. 후보 순서를 섞고 가격·거래량·수급·재무·업종
  지표와 확보한 종목별 공시·기사·테마만 전달한다. 미국 외국인 수급 등 미제공 자료는 추정하지 않는다.
  Claude가 기간별 순위와 시장당 한 개의 전략 조합을 정하고 Codex가 양쪽에 반론한다.
  최초·반론·최종 단계의 원본과 조합을 보존한다. 전략 선택을 위해 별도의 호출을 추가하지 않는다.
  후보 일치, 출처 키, 중복 없는 순위, 예상 기간, 매수 목표가를 검사한다. 출처 키 검사는 인용 내용의 진실성을 보증하지 않는다.
  새 정책은 시장 AI 판단·기존 결정·200일선·국면 신호를 입력받지 않는다.
- v24의 별도 테이블 `policy_days`는 시장·정책 버전·신호일로 선점한다. 입력과 단계별 결과를 보존한다.
  위험 설정·거래비용·모델·지침 등이 달라지면 별도 버전으로 시작한다. 분석과 전체 재계산은 쓰기 잠금 밖에서 실행한다.
  `policy_reports`는 재구성 가능한 요약이다. `GET /api/analytics/shadow?market=KR|US`는 기존 키를 보존하고
  `trial`에 현재 버전 결과, 최근 5회 판단, 각 장부의 최근 20건 가상 거래와 30일 단계별 통계를 담는다.
  계좌·승인·브로커 체결 내역과 별개로 계산한다. 이 기능은 주문을 보내지 않고 성과에 따른 자동 승격도 없다.
  사용자가 선택한 계좌의 현물 레인이 읽기 포트로 당일 장전 신호와 직전 거래일 종가를 확인한다.
  `policy_signal_view.py`가 버전·거래일·장전 시각·세 단계 응답·필수 자료를 재검증한다.
- `policy_sim.py`는 시장별 시작 자본 1억원 또는 10만 달러에 종목별 5%·10%, 총 10%·20%, 최대 2종목을 적용한다.
  같은 종목을 추가 매수하지 않는다. 별도 4개 정량군은 기간과 비중별 정량 1위만 편입한다.
  16개 AI 장부는 기간·시장 위험 시 절반·한도·전원 관망 시 조건부 편입을 조합한다.
  별도 `auto_books` 4개는 같은 장전 결론을 상한과 조건부 편입 동의별로 제한한다.
  이전에 편입한 종목은 이후 AI가 선택한 기간과 무관하게 원래 만기를 따른다.
  기존 비교군 6개는 저장된 스캔 중 10일 종목 수익률이 양수이고 같은 기준일 지수를 앞선 후보를 점수 순으로 뽑는다.
  A는 기존 약세장 문턱, B는 상대 강도 통과 시 허용, C는 약세 신호가 이틀 연속 완화되면 허용한다.
  각각 두 가지 한도를 적용한다. 세 비교군에만 저장된 시장 판단과 국면을 사용한다.
- D일 신호로 D+1 종가에 정수 수량을 산다. 손절 거리는 신호일 ATR 두 배와 진입가 기준 최대 손실 폭 중 작은 값이다.
  종가가 손절가 이하이면 다음 거래 가능한 종가에, 만기에는 그날 거래 가능한 종가에 판다.
  거래량 0, 가격 누락, 거래정지·가격 잠김, 국내 전일 대비 ±29.5% 이상은 체결 불가로 근사한다.
  매수는 건너뛰고 매도는 이월한다. 거래량만으로 장중 정지나 실제 호가 대기열을 알 수 없다.
  수정주가 변경은 직전 저장 종가와 같은 날짜의 새 종가 비율로 수량·손절가를 조정한다.
  거래 불능이 계속되면 마지막 평가액을 유지하므로 `stale`과 청산 대기를 확인한다.
  현금은 그대로 유지하고 왕복 KR 30bp·US 50bp를 매수와 매도에 반씩 부과한다. 두 배 비용도 별도 재생한다.
  청산 투자금 대비 수익률은 청산 순손익 합계 / 해당 포지션의 매수원가 합계다.
- AI 순위 품질은 같은 신호일의 고정 만기 순수익률 차이로 계산한다. 손절과 2종목 한도를 적용하는 장부 성과와 구분한다.
  전원 관망의 기회비용은 최종 1위의 순수익률 기준이다. 시장 위험 효과는 축소 조건에서 두 장부가 함께
  편입·청산한 종목의 초기 자본 대비 순손익 차이를 진입일별로 합산한다. 신뢰구간은 이동 블록 부트스트랩
  2,000회, 블록 길이 5·20, 최소 20개 및 두 블록 이상이다. 여러 정책의 개별 구간에는 다중 비교 보정이 없다.
  실제 AI 판단은 전진 기록으로만 평가한다. 사용법은 [사용 설명서](../../../../docs/user-guide.md)를 참고한다.
