# Exp1 · MNIST 실학습 비교

세 CPU 워커에 배치를 실제 적용해 Fixed Batch, 수정 REX, OmniLearn, LBB, REX의 confirmed·CUSUM·integral·periodic을 비교한다. 비교 순서는 `run_series.py`에 있다. 발표 시점의 구 REX는 기록 출처로 사용한다.

## 학습 조건

| 항목 | 값 |
| --- | --- |
| Task | 현재 저장소의 `worker.tasks.mnist_task:MNISTTask` |
| 데이터와 장치 | MNIST, CPU/Gloo, seed 0 |
| 워커 (rank 순서) | ngds-worker3 / ngds-worker2 / ngds-worker1 |
| CPU 상한 및 PyTorch 스레드 | rank 순서로 3 / 1 / 1 |
| 메모리 요청 및 상한 | 각 1,024 MiB |
| Epoch / 글로벌 배치 | 20 / 768 |
| 학습량 | epoch당 완전 배치 78개와 마지막 96개 샘플 배치, 총 1,580스텝·1,200,000샘플 |
| 체크포인트 | 시작 시점과 100스텝마다 |
| 배치 상한 | 현재 런타임 기본값 768, 각 Calculator의 프로파일 범위 제약 적용 |

`image/`의 CPU 실험 이미지는 현재 Worker에 체크포인트 100스텝 설정을 적용한다. 모든 방법은 매 epoch MNIST 60,000개를 학습한다. 중간발표 때는 매 epoch 마지막 96개를 제외해 총 1,560스텝·1,198,080샘플을 학습했다. 현재 Worker의 텐서 기반 전처리, Coordinator, 통신 경로와 CPU 자원 요청 방식은 유지한다. 당시의 PyTorch 스레드 수는 기록이 없어 이번 실험에서 명시적으로 고정했다.

## 실행

1. `exp0_record_based_test/calculators`를 Operations의 공유 PVC `/implementations/exp1_live_calculators`로 복사한다.
2. 현재 CPU Worker 이미지를 `BASE` 빌드 인수로 넣고 `image/`를 세 VM과 같은 arm64 플랫폼으로 빌드한다. 클러스터가 접근할 수 있는 레지스트리에 푸시한다.
3. 활성 학습이 없는 상태에서 `platform-settings`의 `CPU_WORKER_IMAGE`를 실험 이미지 digest로 지정하고 Operations를 재시작한다. 이전 이미지 참조를 기록해 실험 후 복원한다.
4. Grafana에 접속 가능한 환경에서 아래 명령을 실행한다. 종료된 실행의 저널을 읽을 수 있는 Kubernetes 권한이 필요하다.

```sh
python3 experiment/exp1_live_training/run_series.py --kubeconfig ~/.kube/ngds-vm.yaml
```

기본 순서의 일부만 실행하려면 위치 인수로 메서드 이름을 지정한다. 출력 폴더에 실행 ID가 있으면 그 실행부터 조회한다. 실패한 실행을 새로 시작할 때는 새 `--out` 경로를 사용한다.

## 결과

`results/summary.csv`와 `summary.json`은 전체 실행 시간, 학습 시간, 처리량, 정확도, 적용된 배분 변경 횟수와 rank별 배분 대기 시간의 합을 담는다. `results/<method>/allocations.json`은 첫 적용 배치와 이후 변경점을 담는다. 초기 프로파일링에서 정한 배치와 마지막 96개 샘플 배치는 재배분 횟수에서 제외한다. 각 방법을 한 번씩 실행하는 탐색 비교이며, 실행 시간은 동일 실험 환경에서 측정한 값으로 해석한다.

```sh
python3 experiment/exp1_live_training/analyze_allocations.py
```

`results/allocation_segments.csv`는 같은 배치가 적용된 구간별로 시작·끝 스텝, 완전 배치 수, rank별 로컬 계산 시간 중앙값, 가장 느린 rank와 두 번째 rank의 계산 시간 비율을 기록한다. 같은 구간의 통신·배분 대기 시간도 확인할 수 있다. 중간발표 기록에서 rank 2가 약 700스텝 동안 계속 느렸던 구간과 비교한다.

비교군 네 가지는 재평가 후 예상 이득이 변경 비용을 넘을 때 배치를 바꾸는 공통 조건도 사용한다. 재평가 시점의 영향은 이 조건을 공유하는 네 정책끼리 비교한다.


## CPU 경합 패턴으로 9종 비교

`exp0_record_based_test/calculators`의 `__init__.py`, `_benchmark.py`, `calculator_v6/`를 공유 구현 볼륨의 `exp1_live_v6/`에 복사하면 `v6`를 비교군에 넣을 수 있다. 테스트 패턴 기능이 들어간 Operations와 Worker 이미지로 배포하고, 이전 실험과 같은 Worker 체크포인트 주기를 적용한다.

Grafana에서 패턴을 만든 후 그 ID를 지정한다. 실험에서 선택한 CPU 워커 세 대가 모두 속한 목록에서 패턴을 만들고, 타임라인에서 각 이벤트가 이번 실행에 적용되는지 확인한다.

```sh
python3 experiment/exp1_live_training/run_series.py \
  --kubeconfig ~/.kube/ngds-vm.yaml --test-pattern-id pattern-<id> \
  --out experiment/exp1_live_training/results/p2p_patterns \
  fixed_batch rex omnilearn lbb rex_confirmed rex_cusum rex_integral rex_periodic v6

python3 experiment/exp1_live_training/analyze_test_pattern.py \
  --results experiment/exp1_live_training/results/p2p_patterns \
  --baseline experiment/exp1_live_training/results/p2p
```

판정은 패턴에 기록된 노드와 전체 스텝으로 계산한 구간이 rank별 저널의 실제 적용 구간과 일치하는지 확인한다. `pattern-comparison.csv`에는 무부하 및 패턴 적용 시 학습 시간과 재배분 횟수가, `pattern-events.csv`에는 저하 구간의 첫 재배분까지 걸린 스텝과 저하·회복 구간별 처리량이 들어간다. 첫 재배분까지 걸린 스텝은 구간이 시작된 뒤 생성되어 그 구간에서 적용된 변경을 집계한다.

## 보관한 Grafana 내보내기

- [무부하 9회 요약](results/grafana-export/no-load/summary.csv)
- [부하 9회 요약](results/grafana-export/load/summary.csv)
- [CPU 경합 패턴 원본](inputs/patterns/pattern-36018ffe1aeb4592.json)

두 요약은 2026년 12월 11일의 20 epoch, 글로벌 배치 768 실행 중 각 비교군의 실행 1회를 시간순으로 정리했다. 부하 9회는 모두 같은 패턴을 사용한다. 각 조건 폴더의 `grafana-data.tar.gz`에는 실행 설정, Worker 원자료, Grafana 대시보드 시계열을 포함한다.
