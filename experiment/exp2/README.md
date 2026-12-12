# Exp2 Calculator 비교

MNIST, CPU 워커 3대, 32 Epoch, 글로벌 배치 768, 체크포인트 꺼짐으로 비교한다. 8종의 무부하 실행을 먼저 수행하고, 같은 8종에 패턴 0~9를 각각 적용한다. 이번 계획은 무부하 8회와 부하 80회다.

- `results/no-load/`에는 무부하 실행, `results/load/pattern-NN/`에는 부하 실행을 방법별로 보관한다.
- `results/config.json`에는 실행 설정과 컨테이너 이미지, `results/patterns/`에는 패턴 JSON, `results/calculators.tar.gz`에는 실제 배포에서 사용한 Calculator 소스가 들어간다.
- 완료된 실행 폴더의 `run.json`, `worker-metrics.tar.gz`, `allocations.json`, `result.json`에서 원자료와 검증 결과를 확인할 수 있다.
- 실행 중에는 `PROGRESS.md`가 갱신되며, 모두 처리하면 `REPORT.md`에 다섯 지표의 평균을 정리한다.

매니저에서 K3s 관리자 kubeconfig를 사용할 수 있는 계정으로 다음 명령을 실행한다.

```sh
python3 run.py --output . --pattern-count 10
```
