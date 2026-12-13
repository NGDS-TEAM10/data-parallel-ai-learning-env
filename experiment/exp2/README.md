# Exp2 Calculator 비교

MNIST, CPU 워커 3대, 32 Epoch, 글로벌 배치 768, 체크포인트 꺼짐으로 비교한다. Fixed Batch를 포함한 9종에 무부하와 패턴 0~9를 각각 적용한다. 실행 계획은 무부하 9회와 부하 90회다. 기존 8종의 무부하와 일부 부하 실행을 마친 시점에 Fixed Batch를 추가했다.

- `results/no-load/`에는 무부하 실행, `results/load/pattern-NN/`에는 부하 실행을 방법별로 보관한다.
- `results/config.json`에는 실행 설정과 컨테이너 이미지, `results/patterns/`에는 패턴 JSON, `results/calculators.tar.gz`에는 실제 배포에서 사용한 Calculator 소스가 들어간다.
- 완료된 실행 폴더의 `run.json`, `worker-metrics.tar.gz`, `allocations.json`, `result.json`에서 원자료와 검증 결과를 확인할 수 있다.
- 실행 중에는 `PROGRESS.md`가 갱신되며, 모두 처리하면 `REPORT.md`에 다섯 지표의 평균을 정리한다.

논문 기준 구현은 레거시 `feature/calculator-v6`의 `32dd2c6`에서 가져왔다. LBB v2, OmniLearn v3, REX v1만 교체했다. 기존 V6 REX Profile Cubic과 REX Confirmed의 무부하 실행은 유지했고 이전 배포 이미지는 `results/config-before-paper-refresh.json`에 기록했다.

패턴 0~2는 학습을 시작할 때의 정의를 사용한다. 아직 시작하지 않은 패턴 3~9에서는 이벤트 사이에 최소 1%의 간격을 둔 후, 남은 학습 구간을 이벤트 수만큼 나누고 seed를 사용해 각 구간 안에서 위치를 뽑았다. 각 이벤트의 노드, 강도, 길이는 유지했다.

REX v1은 epoch 길이인 연속 79개 관측을 요구한다. 이 설정에서 Calculator는 마지막 부분 배치를 제외한 정규 78개만 받으므로 REX 변화 검정이 실행되지 않는다. 학습 자체는 매 epoch 60,000개 샘플을 처리한다.

매니저에서 K3s 관리자 kubeconfig를 사용할 수 있는 계정으로 다음 명령을 실행한다.

```sh
python3 run.py --output . --pattern-count 10
```

## REX v6 감지 간격 비교

기존 99회 결과 위에 REX에 v6 감지 로직을 반영한 1스텝판과 4스텝판을 각각 무부하 1회와 패턴 0~9에서 실행한다. 합계는 11종 121회다. 두 변형은 배치 계산과 최근 4스텝 관측 창을 공유한다. Coordinator 평가 주기는 동일하며 변형 내부의 감지 판단 간격만 다르다. 초기에는 패턴마다 순서를 교대하도록 계획했다. 패턴 0의 1스텝판을 시작한 뒤 4스텝판을 우선하도록 남은 순서를 바꿨다.

추가 실행 설정과 소스 해시는 `results/rex-v6-detection.json`, 실제 배포 소스는 `results/rex-v6-calculators.tar.gz`, 동일 패턴을 대응시킨 학습 시간과 재배분 횟수는 `results/rex-v6-paired.csv`에 보관한다. 논문 REX 기준판과 V6 REX Profile Cubic은 별도 구현이다.

고정된 학습 이미지와 테스트 패턴이 있는 K3s 환경에서 아래처럼 배포한 후 추가 실험을 시작한다. `--output`은 기존 Exp2의 `results/config.json`이 있는 실험 폴더다.

```sh
tar --exclude=__pycache__ -czf - exp2_rex_v6 |
  /usr/local/bin/k3s kubectl -n ngds exec -i deploy/operations -- \
    python3 -c "$(cat install_rex_v6.py)"
python3 extend_rex_v6.py --output . --four-steps-first
python3 extend_rex_v6.py --output . --report-only
```


## V6 REX Confirmed 추가 실행

`v6_rex_confirmed_upload:V6REXConfirmedCalculator`의 업로드 소스를 고정한다. 패턴 0으로 먼저 실행한 뒤 패턴 9와 무부하를 1회씩 수행한다. 이 구현의 실행은 3회다. 부하 비교는 동일한 패턴 0과 9의 결과를 사용한다.

이미 등록한 Calculator로 추가 실행하려면 `--with-v6-confirmed`를 함께 지정한다. 실행 설정과 소스 해시는 `results/v6-rex-confirmed.json`, 소스는 `results/v6-rex-confirmed-source.py`에 보관한다.


다운로드 압축본의 V6 REX Confirmed 실측 보정 1스텝판과 보정 없음도 패턴 0에서 각 1회 수행한다. 이 두 비교까지 전체 126회다. 이미 업로드한 두 구현을 추가하려면 `--with-correction-variants`를 지정한다.

## Mac mini 부하 진단

`--repeat-v6-cubic`는 기존 Exp2와 같은 이미지, 워커 구성, 부하 패턴 0으로 V6 Profile Cubic을 한 번 더 실행한다. 이전 실행과 새 실행을 구분하기 위해 재실행 요청 시점의 기존 실행 ID를 고정한다. 진단 결과, Worker 원자료와 호스트 샘플은 `results/diagnostics/v6-cubic-repeat-pattern-00/`에 보관한다. 최초 126회 집계의 V6 Cubic 수치는 기존 실행을 사용한다.

## 보관 결과

[최종 보고서](REPORT.md), [방법별 평균](results/benchmark-means.csv), [무부하 실행별 지표](results/no-load/summary.csv), [부하 실행별 지표](results/load/summary.csv)를 제공한다. [패턴 원본](results/patterns)의 00–09는 위 비교에 사용했고 10–29는 후속 실험을 위해 보관한다. 진단을 다시 시도하려면 [재배분 계측 절차](DECISION_EXPERIMENT.md)를 참고한다.
