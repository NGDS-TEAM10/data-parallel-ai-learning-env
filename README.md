# NGDS 데이터 병렬 학습 환경

하나의 K3s 클러스터에서 여러 노드의 CPU 또는 NVIDIA GPU를 이용해 PyTorch 분산 학습을 실행한다. Grafana에서 Training Task와 Calculator를 선택하고, 노드별 배치 조정과 학습 지표를 비교할 수 있다.

## 매뉴얼

| 문서 | 내용 |
| --- | --- |
| [사용자 매뉴얼](docs/user-manual.md) | 실제 Grafana 화면으로 보는 학습 실행, 결과와 지표 내보내기, 테스트 패턴, 구현 파일 관리 |
| [시스템 설치 및 운영 매뉴얼](docs/installation-and-operations.md) | 시스템 구성도, 관리·컴퓨팅 노드 설치, GPU 준비, 이미지 배포, 설치 확인, 업데이트, 데이터 보관 |

## Calculator

- [개선 설계와 동작](docs/calculator/design.md)
- [Exp3 최종 Calculator 재현](docs/calculator/reproduce.md)

## 프로젝트 구조

```text
.
├── src/
│   ├── operations/     # 학습 실행 관리, K3s 리소스 생성, 파일 관리와 결과 내보내기
│   ├── coordinator/    # Worker 등록, rank별 관측 수집, 배치 조정
│   ├── worker/         # PyTorch DDP 학습, 프로파일링, 체크포인트
│   │   └── tasks/      # Training Task 계약과 기본 학습 구현
│   ├── calculator/     # Calculator 계약, 관측 지표 정의, 기본 배치 전략
│   └── observability/  # Prometheus 지표 전송·조회, GPU 지표 수집, 벤치마크 집계
├── deploy/
│   ├── install.sh      # K3s 클러스터에 시스템 배포
│   ├── grafana/        # 학습 UI, 대시보드, 데이터 소스 설정
│   └── k3s/            # 서비스, 공유 스토리지, 관측 구성
├── experiment/         # 기록 재생 및 실제 분산 학습 비교 실험
├── docs/               # 사용자 매뉴얼, 설치·운영 매뉴얼과 Grafana 캡처
├── tests/              # CPU 분산 학습, 테스트 패턴, 구현체 업로드 스모크 테스트
└── Dockerfile          # Control, CPU Worker, GPU Worker 이미지 빌드
```

Grafana에서 학습을 제출하면 Operations가 Coordinator와 Worker의 실행 리소스를 생성한다. Worker는 선택된 노드에서 학습하며 rank별 관측을 Coordinator에 보낸다. Coordinator는 Calculator의 결정을 Worker에 전달하고, Grafana에서는 실행 기록과 Prometheus 지표를 확인할 수 있다.

## 실험

- [Exp0–Exp3 실험 방법, 테스트 패턴과 결과](experiment/README.md)
