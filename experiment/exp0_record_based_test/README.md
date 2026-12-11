# Exp0 · 기록 기반 배치 배분 실험

중간발표 20 epoch MNIST 실행의 워커 기록을 수정 REX, 네 파생본, OmniLearn, LBB, NGDS v6에 넣어 재할당 판단을 비교한다. 기본 분석 범위는 배치 `[198, 181, 389]`가 유지된 652–1351번 스텝이다.

## 실행

저장소 루트에서 Python 3.11 이상으로 실행한다. 표준 라이브러리와 저장소의 Calculator·Coordinator 코드를 사용한다.

```sh
python3 experiment/exp0_record_based_test/replay.py
```

`results/summary.json`에는 전체 실행과 분석 범위의 평가·트리거·새 배치 제안 횟수 및 첫 발생 스텝이 들어간다. `results/decisions.csv`에는 평가별 입력 상태, 관측 배치와 작업 시간, 발동 이유, 제안 배치가 들어간다. `--focus START END`는 보고 범위를 바꾸며, 탐지 상태를 유지하기 위해 항상 기록의 첫 스텝부터 재생한다.

```sh
python3 experiment/exp0_record_based_test/replay.py --limits 512 512 512 \
  --out experiment/exp0_record_based_test/results/cap-512
python3 experiment/exp0_record_based_test/replay.py --no-periodic-fallback \
  --out experiment/exp0_record_based_test/results/without-periodic-fallback
```

`--limits`는 배치 상한의 민감도를 확인한다. `--no-periodic-fallback`은 CUSUM과 적분형에 있는 주기 보조를 끈다. 주기형은 팀 코드의 기본인 Mann–Whitney 또는 주기 조건을 사용한다.

## 결과 시각화

Matplotlib이 있는 Python 환경에서 기존 결과를 그림으로 만든다. 그림은 같은 결과 폴더의 `replay_timeline.png`에 저장된다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install "matplotlib>=3.8,<4"
.venv/bin/python experiment/exp0_record_based_test/plot_results.py
```

위 패널은 당시 rank별 로컬 작업 시간, 아래 패널은 Calculator별 배치 제안 시점을 보여준다. `--results`에 다른 결과 디렉터리를 지정하면 해당 실행의 분석 범위와 제안을 표시한다.

## 입력 출처와 검증 범위

- `data/rank-*.jsonl`은 2026년 12월 1일에 실행한 `ngds-abd0a3a35c7f4ae89d05`의 rank별 저널에서 실험에 필요한 필드를 추출한 것이다. 3 rank의 1,560스텝, 총 4,680행이다. 각 파일의 SHA-256, 원본 실행·아티팩트 식별자, 같은 날의 참고 실행은 `data/metadata.json`에 있다.
- 중간발표 20 epoch 실험에 적힌 **Pod CPU 상한 1·1·3코어**, **명목 초기 로컬 배치 256**, **글로벌 배치 768**, **전체 Run 276.55초**가 이 기록의 조건과 일치한다. 첫 학습 스텝에서 실제로 적용된 배치는 `[512, 128, 128]`이다. 발표 자료에는 실행별 로컬 배치 상한 수치가 없어, 재생은 현재 런타임의 미설정 기본값 `[768, 768, 768]`을 사용한다. rank별 spline 관측의 최대 배치는 512였다. [실험 설정](https://docs.google.com/presentation/d/1PgtPePEb3ZT6HcumSNgYg75-K31P2X6tn32RMlFs9qE/edit#slide=id.bench2026_setup) · [20 epoch 결과](https://docs.google.com/presentation/d/1PgtPePEb3ZT6HcumSNgYg75-K31P2X6tn32RMlFs9qE/edit#slide=id.bench2026_metrics)
- `data/profile.json`은 당시 초기 체크포인트에 저장된 rank별 spline 관측점이다. 재생에서는 명목 초기 배치와 각 관측점에 저장된 시간으로 Calculator의 `prepare()`를 호출한다. 학습 관측에는 저널에 남아 있는 실제 배치와 배분 버전을 사용한다.
- 재생기는 체크섬을 확인하고, 모든 스텝에서 rank·epoch·배분 버전이 일치하는지 검증한다. 현재 Worker의 `ObservationBuffer`, Coordinator의 `build_bundle()`, Calculator의 `profile_for()`와 `validate_decision()`을 사용한다. 현재 스텝 기반 Worker와 동일하게 완전 배치의 관측만 전달한다. 이 기록의 1,560스텝은 모두 실제 글로벌 배치가 768이었다. 수정 Calculator의 선언에 따라 평가하므로 당시 구 REX의 4스텝 평가 주기가 그대로 적용되지는 않는다.
- 이 실험의 지표는 관측 기록으로 만든 입력에 대해 Calculator가 **재평가를 판단하거나 변경을 제안한 시점**이다. 이후 스텝도 원본 실행에서 적용한 배치와 관측값을 사용한다. 평가 주기가 다르므로 제안 횟수와 함께 평가 횟수를 확인한다. 제안 적용 이후의 학습 시간·정확도·배분 대기를 측정하려면 실제 학습이 필요하다.

## Calculator 스냅샷

`calculators/`는 기존 저장소의 승욱 REX 브랜치 커밋 `1bd81b078a6be2564ef520179099dcbadd395917`에서 수정 REX, CUSUM, 적분, confirmed, 주기형, OmniLearn, LBB와 공통 파일을 복사한 것이다. 새 저장소의 Calculator 계약을 사용하도록 import 경로만 바꿨다. 발표 당시 Calculator는 기록 출처에 해당한다. [팀 REX 비교군 문서](https://github.com/NGDS-TEAM10/control-plane/blob/1bd81b078a6be2564ef520179099dcbadd395917/docs/rex-triggers.md)

OmniLearn은 epoch가 완료될 때 rank별 작업 시간과 처리 샘플 수의 집계값을 읽는다. LBB는 8스텝마다 평가하고, 당시 프로파일에 저장된 관측점에 자신의 3차 성능 모델을 맞춘다. 여덟 방법 모두 기록된 배치를 그대로 입력으로 사용한다.


## NGDS v6 추가 비교

도원의 `feature/calculator-v6` 커밋 `ccc4911a786c8f9fbd0a8dbd86b84bc421b8d29b`에서 `ngds_calculators.v6:V6`와 의존 코드의 스냅샷을 가져왔다. 구현은 `0fb312ede31eaf04d9e0712bca200b190b0a7b02`에 올라왔으며, Exp0에서는 패키지 경로만 조정했다. 기존 일곱 방법은 앞의 승욱 REX 브랜치 스냅샷을 유지한다. [v6 구현](https://github.com/NGDS-TEAM10/control-plane/blob/ccc4911a786c8f9fbd0a8dbd86b84bc421b8d29b/implementations/ngds_calculators/v6.py) · [v6 설계](https://github.com/NGDS-TEAM10/control-plane/blob/ccc4911a786c8f9fbd0a8dbd86b84bc421b8d29b/docs/calculator-versions/v6/specification.md)

v6가 참조하는 순전파·역전파 시간은 같은 원본 저널에서 복구했다. `data/compute-timings.csv`의 4,680행을 기존 기록과 대조한 뒤 rank와 스텝으로 연결한다. 초기 프로파일은 여덟 방법에 동일하게 보존된 REX 로컬 작업 시간 관측점을 넣었다. v6의 실제 배포에서는 계산 구간만 측정하는 전용 프로파일을 사용하므로, 재생에서 나온 배치 크기와 변경 횟수는 이 프로파일 차이의 영향을 받는다.

652–1351번 스텝에서 v6는 175회 평가했다. 새 프로파일 탐색의 제안 40건, 미세 보정 제안 95건, 롤백 1건을 기록했다. 첫 새 탐색은 659번 스텝에서 기록상 배치 `[198, 181, 389]`에 대해 `[276, 378, 114]`를 제안했다. 655번의 첫 출력은 앞서 기록된 배치 `[214, 438, 116]`로 돌아가는 롤백이었다. 재생에서는 제안한 배치를 이후 스텝에 적용하지 않으므로, 실제 적용 결과에 의존하는 미세 보정·롤백 건수는 실행 성능의 근거로 쓰지 않는다. 배치 상한 512와 주기 보조 비활성 조건에서도 v6의 분석 범위 집계는 같았다.
