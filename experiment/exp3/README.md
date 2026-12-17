# Exp3 REX 감지와 V6 통합 비교

MNIST CPU를 32 epoch 동안 전역 배치 750으로 학습한다. Exp2의 Worker 순서와 CPU·스레드 3/1/1, 메모리 1024 MiB, 학습 태스크를 그대로 사용한다. 체크포인트는 생성하지 않는다. 각 단계에서 무부하와 패턴 0~9를 실행하며, 조건마다 방법 순서를 순환한다.

- `inputs/patterns`는 Exp2에서 확정한 패턴이다. 실행기는 서버에 올라온 실제 패턴과 일치하는지 검사한다.
- `results/preflight`에는 기준 REX의 80스텝 검정, Confirmed, 4스텝 요청판의 3 epoch 사전 학습과 상세 기록을 보관한다.
- `results/stage1`과 `results/stage2`는 각각 88회다. 각 단계의 매니페스트에는 실행 순서, 실제 Calculator 선택값, 배포 이미지, 소스 SHA-256이 들어간다.
- 각 실행은 rank별 2,560스텝, 총 1,920,000개 샘플, 지정 스텝의 부하 이벤트를 확인한 뒤 유효하다고 기록한다. 실행 설정, 배치 변경, Worker 원자료를 보관한다.
- `results/preflight-v6`에서는 V6 Cubic과 통합본을 같은 부하 조건에 놓고, 통합 감지기가 실제로 실행됐는지 확인한다. 상세 계측은 두 사전 학습에서 사용한다.
- `results/selection.json`은 1차의 패턴별 대응 차이로 감지 로직을 선택한다. 부하에서 10개 중 과반 우세와 무부하 비용 5% 이하를 먼저 적용한다. 그 뒤 부하에서 REX 대비 개선율 중앙값으로 고른다. 기준을 만족한 방법이 없으면 탐색적 통합으로 기록한다.
- `results/REPORT.md`와 각 단계의 CSV에는 5개 벤치마크 평균, 재배분 횟수, 패턴별 대응 차이가 들어간다. 패턴 0~9는 선발과 비교에 모두 사용하므로 새 패턴에 대한 일반화에는 별도 검증이 필요하다.

1차의 REX v6 감지 함수는 팀원 브랜치의 `c01e02e1`과 대조했다. `REXV6FourStepEvaluationCalculator`는 기존 4스텝 감지판의 Coordinator 요청도 4스텝 간격으로 바꾼 비교군이다.

V6 통합본은 `V6REXProfileLBBCubic`을 상속한다. 선택한 감지기에 중간 스텝 원자료를 순서대로 공급한다. 감지기를 평가하는 간격과 V6가 배치를 결정하는 간격을 각각 유지한다. V6 프로파일링, 배치 탐색, 실측 보정 코드를 그대로 사용한다. 누적형 감지기의 예측 기준에는 같은 프로파일 값에 대한 REX 스플라인을 쓴다.

실행기는 공유 플랫폼의 활성 학습과 정리가 끝날 때까지 기다린다. 관리 VM에 8 GiB 미만이 남거나 실험 노드가 준비되지 않으면 제출을 보류한다. Mac 감시가 5 GiB 미만을 확인하면 다음 제출을 보류하고 7 GiB 이상으로 복구되면 재개한다. 확인한 원자료는 Mac의 이 실험 폴더에 동기화한다.


[Calculator 설계](../../docs/calculator/design.md) · [최종 Calculator 등록 및 재현](../../docs/calculator/reproduce.md)

## 결과와 원자료

- [최종 보고서](results/REPORT.md) · [패턴 입력 00–09](inputs/patterns) · [감지 로직 선정 기록](results/selection.json)
- 1차 · [매니페스트](results/stage1/manifest.json) · [방법별 평균](results/stage1/benchmark-means.csv) · [실행별 지표](results/stage1/individual.csv) · [동일 패턴 대응 비교](results/stage1/paired-learning-time.csv)
- 2차 · [매니페스트](results/stage2/manifest.json) · [방법별 평균](results/stage2/benchmark-means.csv) · [실행별 지표](results/stage2/individual.csv) · [동일 패턴 대응 비교](results/stage2/paired-learning-time.csv)
- [감지 로직 사전 학습](results/preflight) · [V6 통합본 사전 학습](results/preflight-v6) · [제외된 실행](results/rejected) · [운영 기록](results/supervision)

무부하 원자료는 각 단계의 `no-load/<방법>/`에, 부하 원자료는 `load/pattern-NN/<방법>/`에 있다. `result.json`에서 결과 집계에 포함된 실행과 지표를 확인할 수 있다. 단계별 `calculators.tar.gz`에는 실제 실행에 사용한 Calculator와 MNIST 태스크 소스가 있다.
