# 실험 자료

| 실험 | 비교 범위 | 주요 자료 |
| --- | --- | --- |
| [Exp0](exp0_record_based_test/README.md) | 중간발표 관측 기록을 사용한 Calculator 재생 실험 | [입력·관측 기록](exp0_record_based_test/data), [재생 도구](exp0_record_based_test/replay.py) |
| [Exp1](exp1_live_training/README.md) | MNIST CPU 20 epoch, 글로벌 배치 768. 무부하와 CPU 경합에서 각 9종 실학습 | [경합 패턴](exp1_live_training/inputs/patterns), [무부하 원자료](exp1_live_training/results/grafana-export/no-load), [부하 원자료](exp1_live_training/results/grafana-export/load) |
| [Exp2](exp2/README.md) | MNIST CPU 32 epoch, 글로벌 배치 768. Fixed Batch와 논문 기준 구현, REX·V6 변형 비교 | [결과 보고서](exp2/REPORT.md), [지표 집계](exp2/results/benchmark-means.csv), [30개 패턴](exp2/results/patterns) |
| [Exp3](exp3/README.md) | MNIST CPU 32 epoch, 글로벌 배치 750. 감지 로직 비교 후 선정 로직을 V6에 통합 | [결과 보고서](exp3/results/REPORT.md), [실행 패턴 10개](exp3/inputs/patterns), [1차 집계](exp3/results/stage1/benchmark-means.csv), [2차 집계](exp3/results/stage2/benchmark-means.csv) |

## 테스트 패턴과 결과 조회

- Exp1의 경합 패턴은 당시 Grafana 내보내기에 포함된 실행 설정에서 가져왔다. 내보내기는 조건별 9개 실행의 요약 CSV, Worker 기록, Grafana 대시보드 시계열을 포함한다.
- Exp2의 `00.json`–`09.json`을 본 비교에 사용했다. `10.json`–`29.json`은 이후 실험용으로 생성한 패턴이다.
- Exp3의 `00.json`–`09.json`은 Exp2에서 사용한 JSON과 동일하다. Exp3의 두 단계 매니페스트는 실행 순서, 패턴, Calculator 식별자, 배포 이미지와 소스 해시를 기록한다.
- Exp2·Exp3의 실행별 `run.json`은 설정과 상태, `result.json`은 지표와 유효성, `allocations.json`은 실제 배치 변경점, `worker-metrics.tar.gz`는 Worker 원자료를 담는다. 보고서와 실험별 CSV에서 먼저 전체 결과를 보고 해당 실행 디렉터리로 이동할 수 있다.

새 실행에는 별도 출력 디렉터리를 지정한다. 재현에 필요한 Calculator 스냅샷과 설정은 각 실험의 README에 연결돼 있다.
