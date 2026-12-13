# Exp3 REX 감지와 V6 통합

MNIST CPU 32 epoch, 전역 배치 750, 체크포인트 꺼짐. CPU·스레드 할당은 3/1/1이다.
무부하와 패턴 0~9에서 방법별 실행 순서를 순환했다. 새 패턴에 대한 검증에는 별도 실험이 필요하다.

선정 감지 로직은 **rex_v6_4step_evaluation**이다.

## 핵심 결과

본 실험 176회를 모두 검증했다. 1차는 03:47~10:27, 2차는 10:31~17:24에 실행했다. 시간대는 한국 표준시다.

- **1차**에서 `REXV6FourStepEvaluationCalculator`의 부하 평균 학습 시간은 183.66초였다. 감지와 배치 계산을 공유하는 기존 4스텝판은 200.10초였다. Coordinator 평가 요청도 4스텝으로 맞춘 새 구현이 10개 패턴 모두에서 빨랐으며, 대응 차이의 평균은 16.44초, 중앙값은 17.24초였다. 논문 REX 기준판은 사전 학습에서 80스텝 검정에 들어갔고, 본 실험의 부하 평균은 263.38초였다.
- **2차**에서 `V6REXBestDetectorCalculator`의 무부하 학습 시간은 171.69초, `V6REXProfileLBBCubic`은 185.50초였다. 부하 평균은 통합본 184.32초, Cubic 182.59초였다. 통합본은 10개 중 5개 패턴에서 빨랐고, 대응 차이의 중앙값은 통합본이 0.10초 느렸다.
- 패턴 6에서 Cubic 학습은 15:10:14에 끝났고, 통합본은 15:11:24~15:14:33에 실행됐다. 워커3의 커널과 패키지 자동 갱신은 통합본 학습 중인 15:13경에 시작됐다. 패턴 6을 포함한 부하 전체에서 통합본은 평균 1.73초 느렸고, 패턴 6을 빼면 평균 0.31초 느렸다. 두 계산 모두 부하에서 일관된 개선을 보여주지 않았다.

## 운영 기록

워커3의 가상 디스크가 커지며 Mac 여유 디스크가 약 0.1 GiB까지 줄었다. 워커를 재가동했고, 커널이 `6.8.0-147-generic`에서 `6.8.0-155-generic`으로 바뀌었다. 패턴 6의 Confirmed 재시도는 실행 단위 벤치마크에 실패 시도까지 합산돼 [제외 기록](rejected/stage2/6/v6_confirmed)으로 보관했다. 평균과 대응 비교에는 새 ID로 성공한 한 번의 실행만 들어갔다. 이후 전체 176회에 대해 각각 2,560스텝과 1,920,000개 샘플을 다시 확인했다.

실험 종료 뒤 네 VM의 패키지 업데이트 예약을 원복했다. 자세한 시각과 조치는 [운영 이벤트](supervision/events.tsv)와 [상태 기록](supervision/health.tsv)에 있다.

## 1차 · REX 감지 로직

| 구분 | Calculator | 학습 준비 (s) | 학습 (s) | 계산 부하 (core·s) | CPU 불균형 | 계산 시간 불균형 (s²) | 재배분 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 무부하 | exp3_calculators.paper_baselines.rex_reference:REXReferenceCalculator | 1.68944 | 237.562 | 627.9 | 0.000457194 | 1.58965e-05 | 12.0 |
| 부하 | exp3_calculators.paper_baselines.rex_reference:REXReferenceCalculator | 1.64124 | 263.379 | 640.186 | 0.00602739 | 0.00041861 | 17.9 |
| 무부하 | exp3_calculators.exp1_live_calculators.rex_confirmed:REXConfirmedCalculator | 1.63266 | 187.66 | 624.636 | 0.00034474 | 8.28735e-06 | 2.0 |
| 부하 | exp3_calculators.exp1_live_calculators.rex_confirmed:REXConfirmedCalculator | 1.66599 | 204.126 | 624.856 | 0.00192713 | 0.000101132 | 12.6 |
| 무부하 | exp3_calculators.exp1_live_calculators.rex_cusum:REXCUSUMCalculator | 1.68191 | 184.556 | 625.763 | 0.000403201 | 8.04165e-06 | 0.0 |
| 부하 | exp3_calculators.exp1_live_calculators.rex_cusum:REXCUSUMCalculator | 1.66217 | 203.017 | 627.602 | 0.00143353 | 7.87494e-05 | 19.7 |
| 무부하 | exp3_calculators.exp1_live_calculators.rex_integral:REXIntegralCalculator | 1.66189 | 184.818 | 623.238 | 0.000308413 | 7.74313e-06 | 0.0 |
| 부하 | exp3_calculators.exp1_live_calculators.rex_integral:REXIntegralCalculator | 1.64602 | 199.81 | 621.693 | 0.0017321 | 7.734e-05 | 20.3 |
| 무부하 | exp3_calculators.exp1_live_calculators.rex_periodic:REXPeriodicCalculator | 1.65002 | 184.512 | 624.01 | 0.000446432 | 7.03944e-06 | 0.0 |
| 부하 | exp3_calculators.exp1_live_calculators.rex_periodic:REXPeriodicCalculator | 1.65499 | 205.489 | 633.552 | 0.00191254 | 9.81196e-05 | 11.6 |
| 무부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6Calculator | 1.66783 | 187.778 | 635.889 | 0.000319381 | 7.85791e-06 | 9.0 |
| 부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6Calculator | 1.64277 | 199.399 | 620.448 | 0.00154526 | 6.89204e-05 | 66.4 |
| 무부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6FourStepCalculator | 1.64167 | 185.009 | 629.217 | 0.00052 | 8.64443e-06 | 19.0 |
| 부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6FourStepCalculator | 1.64997 | 200.102 | 620.614 | 0.00183708 | 7.59835e-05 | 53.8 |
| 무부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6FourStepEvaluationCalculator | 1.62332 | 172.408 | 639.954 | 0.000857989 | 1.2408e-05 | 14.0 |
| 부하 | exp3_calculators.exp2_rex_v6.rex_v6:REXV6FourStepEvaluationCalculator | 1.6632 | 183.662 | 626.206 | 0.00212064 | 7.45377e-05 | 56.1 |

패턴별 학습 시간은 rex과 대응시켰다. 음수는 비교군이 더 빠르다.

| 방법 | 대응 차이 중앙값 (s) | 더 빠른 패턴 |
| --- | ---: | ---: |
| confirmed | -49.61 | 10/10 |
| cusum | -52.89 | 10/10 |
| integral | -54.61 | 10/10 |
| periodic | -49.57 | 10/10 |
| rex_v6_1step | -54.55 | 10/10 |
| rex_v6_4steps | -51.27 | 10/10 |
| rex_v6_4step_evaluation | -70.11 | 10/10 |

## 2차 · V6 통합

| 구분 | Calculator | 학습 준비 (s) | 학습 (s) | 계산 부하 (core·s) | CPU 불균형 | 계산 시간 불균형 (s²) | 재배분 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 무부하 | exp3_stage2_calculators.paper_baselines.rex_reference:REXReferenceCalculator | 1.63782 | 234.638 | 624.142 | 0.00014399 | 8.20622e-06 | 9.0 |
| 부하 | exp3_stage2_calculators.paper_baselines.rex_reference:REXReferenceCalculator | 1.68906 | 270.323 | 640.683 | 0.00706846 | 0.000546179 | 15.4 |
| 무부하 | exp3_stage2_calculators.paper_baselines.lbb_reference:LBBReferenceCalculator | 1.40211 | 200.558 | 652.03 | 0.000479736 | 1.98756e-05 | 1764.0 |
| 부하 | exp3_stage2_calculators.paper_baselines.lbb_reference:LBBReferenceCalculator | 1.43166 | 213.92 | 644.914 | 0.00134826 | 8.52075e-05 | 1936.5 |
| 무부하 | exp3_stage2_calculators.paper_baselines.omnilearn_reference:OmniLearnReferenceCalculator | 0 | 174.631 | 658.809 | 0.000498233 | 1.04926e-05 | 1.0 |
| 부하 | exp3_stage2_calculators.paper_baselines.omnilearn_reference:OmniLearnReferenceCalculator | 0 | 191.453 | 650.419 | 0.00249826 | 0.000172887 | 6.1 |
| 무부하 | exp3_stage2_calculators.v6_rex_profile:V6REXProfileLBBCubic | 1.67479 | 185.504 | 691.413 | 0.000757299 | 1.14405e-05 | 71.0 |
| 부하 | exp3_stage2_calculators.v6_rex_profile:V6REXProfileLBBCubic | 1.66451 | 182.59 | 634.504 | 0.00142001 | 5.77084e-05 | 106.0 |
| 무부하 | exp3_stage2_calculators.v6_best:V6REXBestDetectorCalculator | 1.69415 | 171.693 | 644.729 | 0.00064497 | 9.31625e-06 | 21.0 |
| 부하 | exp3_stage2_calculators.v6_best:V6REXBestDetectorCalculator | 1.66658 | 184.324 | 641.484 | 0.00192921 | 5.30756e-05 | 128.9 |
| 무부하 | exp3_stage2_calculators.v6_rex_confirmed_upload:V6REXConfirmedCalculator | 1.70588 | 187.554 | 630.439 | 0.000473226 | 7.72065e-06 | 31.0 |
| 부하 | exp3_stage2_calculators.v6_rex_confirmed_upload:V6REXConfirmedCalculator | 1.66753 | 202.012 | 629.425 | 0.00151933 | 8.21053e-05 | 76.0 |
| 무부하 | exp3_stage2_calculators.v6_rex_confirmed_correction_variants_upload:V6REXConfirmedOneStepCorrectionCalculator | 1.66329 | 187.827 | 631.625 | 0.000411076 | 9.86749e-06 | 76.0 |
| 부하 | exp3_stage2_calculators.v6_rex_confirmed_correction_variants_upload:V6REXConfirmedOneStepCorrectionCalculator | 1.68066 | 201.256 | 630.405 | 0.00136245 | 7.8237e-05 | 101.6 |
| 무부하 | exp3_stage2_calculators.v6_rex_confirmed_correction_variants_upload:V6REXConfirmedNoCorrectionCalculator | 1.63235 | 191.056 | 638.138 | 0.000500978 | 9.21694e-06 | 37.0 |
| 부하 | exp3_stage2_calculators.v6_rex_confirmed_correction_variants_upload:V6REXConfirmedNoCorrectionCalculator | 1.66398 | 206.34 | 636.71 | 0.00240732 | 0.000147333 | 38.5 |

패턴별 학습 시간은 v6_cubic과 대응시켰다. 음수는 비교군이 더 빠르다.

| 방법 | 대응 차이 중앙값 (s) | 더 빠른 패턴 |
| --- | ---: | ---: |
| rex | 79.78 | 0/10 |
| lbb | 31.00 | 0/10 |
| omnilearn | 10.50 | 1/10 |
| v6_best | 0.10 | 5/10 |
| v6_confirmed | 18.87 | 0/10 |
| v6_confirmed_1step_correction | 18.88 | 0/10 |
| v6_confirmed_no_correction | 21.94 | 0/10 |

