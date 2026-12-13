# 재배분 감지 실학습 검증

Exp2의 패턴별 실측 비교에 덧붙여 재배분이 지연된 이유를 확인한다. 기존 REX 기준판의 관측 창은 연속 79스텝을 요구했으며, Exp2의 글로벌 배치 768에서는 각 epoch의 부분 배치가 관측에서 빠져 연속 78스텝까지만 제공됐다. 새 검증은 MNIST 학습 데이터 60,000개를 나누어 떨어지게 하는 글로벌 배치 750을 사용한다. 모든 비교군에서 같은 모델, 노드, CPU·스레드 3/1/1, 메모리 1 GiB, 체크포인트 꺼짐, 초기 배치와 프로파일을 적용한다. Exp2의 글로벌 배치 768 결과와는 별도 실험으로 해석한다.

## 실학습 순서

1. 무부하 상태에서 비교군별로 최소 2 epoch를 실행한다. 80스텝짜리 연속 관측 창과 Coordinator 기록, 실제 배치 적용 스텝이 서로 맞는지 확인한다.
2. 동일한 구간에 크게 지속되는 부하를 한 번 준다. REX 기준판에서 검정이 실제로 실행되고 반응할 수 있는지 확인하는 대조 조건이다.
3. 같은 Worker에 약한 부하를 충분히 오래 준다. 확인할 결과는 작은 계산 지연이 지속된 동안의 발생 횟수, 부하 시작부터 감지 및 첫 재배분까지의 스텝, 지연 누적 시간이다. 설정 강도 대신 Worker 실측 시간 차이로 부하가 의도대로 만들어졌는지 확인한다.
4. 같은 Worker에 지연이 높고 낮은 구간을 교대로 준다. 주기는 단기 관측 창 안에 여러 번 진동이 들어가도록 정하고, 장기 창의 앞뒤에 유사한 값이 포함되는지 확인한다. 기존 퍼센트 기반 테스트 패턴은 전체 학습 길이의 1%보다 촘촘한 간격을 표현하기 어려우므로, 짧은 진동 조건에는 스텝 단위 주기로 부하를 주는 실험 입력이 필요하다.
5. V6 비교에서는 **같은 V6 배치 계산과 초기 배치**에서 기존 감지와 Confirmed를 비교한다. 먼저 평가 요청을 양쪽 모두 4스텝 간격으로 맞춘다. Confirmed가 중간 3스텝까지 원자료로 처리하는지 확인한다. 그 뒤 Confirmed의 감지 로직과 관측량을 고정한 채 1스텝과 4스텝 요청을 비교해 통신·대기 비용을 측정한다.
6. 동일한 조건을 최소 3회 반복한다. 한 반복 안에서 방식의 실행 순서를 교차하고, 학습시간·감지 지연·실제 재배분 성공률을 실행 단위로 비교한다. 학습이 끝날 때까지 반응하지 않은 실행도 반응률 집계에 포함한다.

## 기록 조회

기존 `v6_rex_confirmed_upload:V6REXConfirmedCalculator`를 등록한 환경에 [4스텝 평가판](v6_rex_confirmed_4step.py)을 추가한다. 4스텝판은 이 구현을 상속해 Coordinator 요청 간격만 바꾸고, 기존 24스텝 관측과 초기 배치·감지·배치 계산은 상속한다.

학습 요청에 `"record_decision_trace": true`를 추가한다. 완료 후 기존 실행 기록의 원자료 ZIP에 `coordinator-decisions.jsonl`이 포함된다.

| 기록 | 확인하는 내용 |
| --- | --- |
| `prepared` | Worker별 프로파일 측정값, 배치 상한, 학습 시작 배치 |
| `evaluation` | 관측값 준비 여부, 지표별 연속 관측 길이, 탐색 함수 호출 여부, 함수별 실행 시간, 결정 전후 배치와 적용 예정 스텝 |
| `released` | 변경 배치를 모든 Worker가 수신 확인한 스텝과 배치 버전 |
| Worker `rank-*.jsonl` | 실제 배치, 계산 시간, 부하 발생 스텝, 관측 제출·결정 응답·로컬 적용과 수신 확인에 든 시간 |

`should_reallocate_seconds`는 검사 훅 실행 시간이다. `calculate_seconds`에는 `calculate()` 내부에서 감지나 보정을 구현한 Calculator의 작업도 포함된다. 지원하는 Calculator에서는 마지막 감지 사유, 이득, p값이 담긴 확인 기록을 함께 저장한다. 마지막 확인 기록은 동일 신호가 여러 줄에 나타날 수 있어, rank와 확인 스텝으로 중복을 제거한다. 검정에 진입하지 못한 구간은 p값을 만들지 않으며 관측 길이로 판단한다. 실제 감지 함수의 p값이 누락되거나 검정이 기각된 경우에는 저장된 Worker 시계열에서 같은 통계량을 재계산한다.

같은 노드에 대한 실험은 하나씩 실행한다. 각 실행의 설정과 Calculator 소스 해시를 저장한 뒤, 실험 실행기가 완료와 리소스 정리를 확인한 다음 다음 실행을 제출한다.


REX 기준판의 p값과 검정 제외 사유를 확인하려면 ZIP에서 해당 시도 폴더를 푼 뒤 아래 명령을 실행한다. 재생 결과가 실제 배치 계산 호출 기록과 다르면 오류로 표시한다.

```sh
PYTHONPATH=src python3 experiment/exp2/replay_reference_windows.py   /path/to/extracted/runs/run-id/metrics/run-id-a1
```


Worker의 `observations_submit_seconds`는 관측 준비와 제출의 호출 시간, `decision_response_seconds`는 Coordinator 결정 대기, `decision_apply_seconds`는 배치 로컬 반영과 변경 시 Worker 수신 확인을 포함한다. 세 값의 합은 해당 rank의 `allocation_wait_seconds`다.

## Calculator 내부 기록

준비 단계에서는 Calculator 프로필과 프로파일 계획을 기록한다. 계획에는 측정 배치, 모드, 워밍업 수와 반복 수가 들어간다. rank별 raw probe와 같이 저장되므로 실제로 성공한 측정점과 계획을 대조할 수 있다. 계측한 Calculator는 모델에 넣은 대표값, 다항식 계수와 배치 스케일, 스플라인이나 PCHIP의 절점도 기록한다.

평가 단계에서는 지표별 요구 조건과 rank별 관측 범위·개수·연속 길이, 집계 지표의 입력값, Calculator 제안, Coordinator가 확정한 배치와 전체 Worker 확인을 기록한다. raw 시계열은 기존 Worker JSONL에서 관측 범위에 맞춰 조회한다.

| Calculator 내부 사건 | 기록하는 내용 |
| --- | --- |
| 감지 조건 | 검정 창 길이와 부족 사유, 단기·장기 p값과 임계값, Confirmed 후보의 방향·유예 스텝·만료 |
| 누적·주기 감지 | 실측값과 예측값, 오차, 누적값과 문턱값, 주기 예약·쿨다운·최종 신호 |
| 새 배치 탐색 | 평가한 후보와 비용, REX의 GP 길이와 탐색 후보, LBB의 편차와 조정 유형, OmniLearn의 rank별 비례 보정과 문턱값 |
| V6 계산·실측 보정 | 기존 예측과 실측의 보정 배율, 배치 후보·예상 이득, 보정 창과 초과 측정 수, 이동 한도와 롤백 |
| 오류 | 준비·감지·계산·결정 검증 중 실패한 단계, 오류와 그때까지 남은 내부 사건 |

각 평가 행의 `calculator_diagnostics.gate`와 `calculator_diagnostics.allocation`에서 감지 훅과 배치 계산 내부 사건을 각각 찾을 수 있다. 검정의 선행 조건이 실패하거나 단락 평가로 검정을 건너뛰면 p값은 `null`이다. 각 호출당 내부 사건은 최대 128개, JSON 64 KiB까지 기록하며 초과분과 직렬화할 수 없는 사건은 `dropped`에 집계한다. 비교 실험의 모든 방법에서 계측 여부를 같게 적용한다.

### Exp2 구현으로 준비

이 브랜치의 런타임에는 기록 수집이 들어 있다. 실험에 쓰인 정확한 구현에는 아래 명령으로 진단 출력을 추가한다. 원본 Exp2 스냅샷은 읽기만 하고, 타깃 디렉터리는 새로 만들어야 한다. 메트릭 처리에 Exp2에서 사용한 OmniLearn EWMA 지원을 포함한다.

```sh
python3 experiment/exp2/prepare_diagnostic_calculators.py /path/to/exp2/results /path/to/new-instrumented-implementations
```

생성한 디렉터리에는 기존 동적 로드 모듈명과 패키지 구조를 유지한 구현체, `diagnostics-sources.json`의 원본·계측본 SHA-256 목록이 들어 있다. 구성한 실험 배포의 공유 구현체 볼륨에는 이 디렉터리의 내용을 배치하고, 그 실행의 요청에 `record_decision_trace`를 지정한다. ZIP에 추출한 행에서 아래처럼 검정 기록을 조회할 수 있다.

```sh
jq -c 'select(.event=="evaluation") | .source_step as $step |
  (.calculator_diagnostics.gate.events[]?, .calculator_diagnostics.allocation.events[]?) |
  select(.event=="mann_whitney" or .event=="confirmation_test") |
  {source_step: $step} + .' coordinator-decisions.jsonl
```

다른 Calculator를 계측하려면 실제 판단을 내리는 위치에서 `calculator.diagnostics.record("이벤트 이름", 값=데이터)`를 호출한다. 기존 Calculator 메서드와 반환 형식은 그대로 사용한다. 내부 사건을 추가한 모듈의 진단 필드만 실질적인 내부 근거로 해석할 수 있다.
