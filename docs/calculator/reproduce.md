# Exp3 최종 Calculator 재현

최종 비교인 Exp3 Stage 2의 통합 Calculator 선택값은 `exp3_stage2_calculators.v6_best:V6REXBestDetectorCalculator`다. 그 안에서 선택된 감지기는 `REXV6FourStepEvaluationCalculator`다. [Stage 2 매니페스트](../../experiment/exp3/results/stage2/manifest.json) · [선정 기록](../../experiment/exp3/results/selection.json)

## 구현체 등록

1. [설치 및 운영 매뉴얼](../installation-and-operations.md)에 따라 클러스터를 준비한다. 동일 환경 재현에는 Stage 2 매니페스트의 Control·CPU Worker 이미지와 노드 구성을 사용한다.
2. [Stage 2 소스 아카이브](../../experiment/exp3/results/stage2/calculators.tar.gz)에서 `exp3_stage2_calculators/` 패키지를 공유 구현체 경로 `/implementations`에 등록한다. 아카이브에는 `_winner.py`, 통합 Calculator, 감지기와 부모 모듈이 포함된다. 함께 보관된 `worker/tasks/mnist_task.py`가 배포된 MNIST Task와 일치하는지도 매니페스트의 SHA-256으로 확인한다.
3. Grafana 학습 설정의 Calculator 목록 또는 직접 입력에서 위 선택값을 사용한다. 패키지의 상대 import를 유지하려면 공유 경로에 패키지 단위로 배치한다. [구현 관리 화면](../user-manual.md) · [실험 당시 등록·검증 코드](../../experiment/exp3/finish.py)

깨끗한 설치에서 저장소 루트를 기준으로 다음 명령으로 Calculator 패키지를 등록할 수 있다. 명령의 `ngds`는 배포 네임스페이스다. 동일 이름의 패키지가 이미 있으면 먼저 매니페스트와 비교한다.

```bash
kubectl -n ngds exec -i deploy/operations -- sh -ec   'cd /implementations; test ! -e exp3_stage2_calculators; tar -xzf - exp3_stage2_calculators'   < experiment/exp3/results/stage2/calculators.tar.gz
```

## 실행과 결과 확인

- 단일 비교 실행은 MNIST CPU, **32 epoch**, **Global Batch 750**, 체크포인트 꺼짐으로 맞춘다. Worker 순서·CPU·스레드·메모리는 매니페스트를 따르고, 비교할 부하 패턴은 [패턴 입력 00–09](../../experiment/exp3/inputs/patterns)의 이벤트와 일치시킨다. 무부하 비교에서는 패턴을 선택하지 않는다.
- 전체 Exp3 비교는 [실험 README](../../experiment/exp3/README.md)의 사전 실행과 단계 순서를 따른다. [실행기](../../experiment/exp3/run.py)는 별도 `--output` 경로를 요구하며, 이전 단계 완료 여부, Calculator 등록과 패턴 일치 여부를 검사한다.
- 결과의 Calculator 선택값과 조건이 매니페스트와 일치하는지 확인한다. 전체 결과와 해석은 [Exp3 보고서](../../experiment/exp3/results/REPORT.md), 동일 패턴별 시간 비교는 [Stage 2 대응 비교 CSV](../../experiment/exp3/results/stage2/paired-learning-time.csv)에 있다.
