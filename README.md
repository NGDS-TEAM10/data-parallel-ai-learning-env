# NGDS 데이터 병렬 학습 환경

하나의 K3s 클러스터에서 여러 노드의 CPU 또는 NVIDIA GPU를 이용해 PyTorch 분산 학습을 실행한다. Grafana에서 Training Task와 Calculator를 선택하고, 노드별 배치 조정과 학습 지표를 비교할 수 있다.

## 매뉴얼

| 문서 | 내용 |
| --- | --- |
| [사용자 매뉴얼](docs/user-manual.md) | 실제 Grafana 화면으로 보는 학습 실행, 결과와 지표 내보내기, 테스트 패턴, 구현 파일 관리 |
| [시스템 설치 및 운영 매뉴얼](docs/installation-and-operations.md) | 시스템 구성도, 관리·컴퓨팅 노드 설치, GPU 준비, 이미지 배포, 설치 확인, 업데이트, 데이터 보관 |

## 실험

- [기록 기반 Calculator 비교](experiment/exp0_record_based_test/README.md)
- [실제 분산 학습 비교](experiment/exp1_live_training/README.md)
