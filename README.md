# 운동 상상 뇌파의 시공간적 제약 극복에 관한 연구 (NEUROLINK / 팀 영크크)

> **감각운동 저채널(5~7ch) 최적화, 공분산 안정화 및 인과적 테스트 시점 적응(Causal Test-Time Adaptation) 기반 MI-BCI**
>
> 국립부경대학교 컴퓨터·인공지능공학부 캡스톤 디자인 (지도교수: 김훈희)
> 참여 팀원: 오예진 · 강고은 · 김희영 · 우민지

---

## 1. 연구 개요

운동 상상 뇌-컴퓨터 인터페이스(Motor Imagery Brain-Computer Interface, MI-BCI)는 사지 운동이 어려운 사용자의 의도를 뇌전도(Electroencephalography, EEG) 신호만으로 해독하여 외부 기기를 제어하는 보조 기술입니다. 그러나 기존 16~64채널 습식 풀캡 기반 MI-BCI는 실전 환경에서 다음 두 가지 구조적 제약에 직면합니다.

1. **공간적 제약 (Spatial Constraint)**: 다전극 착용 부담, 외곽 잡음(전두부 EOG, 측두부 EMG, 후두부 시각 알파파) 유입, 그리고 250 Hz 샘플링의 짧은 실시간 제어 윈도우(0.5~1.0초)에서 16채널 공분산(136 파라미터)이 100% 악조건(Ill-conditioned) 상태에 빠지는 차원의 저주
2. **시간적 제약 (Temporal Constraint)**: 날짜 변경 및 전극 재착용에 따른 공분산 분포 이동(Covariate Shift)과 분류기 출력 로짓 영점 편향(Bias Shift)

본 프로젝트는 **Mentalab Explore Pro(16채널 무선 습식 EEG, 250 Hz)**로 직접 수집한 4인 다일자 오프라인(3,009 트라이얼) 및 실전 온라인 게임(50 골든 세션, 2,500 트라이얼) 데이터와 **PhysioNet EEGBCI 100명 공개 데이터셋**을 바탕으로 이를 해결하는 경량 프레임워크를 제안·구현합니다.

### 핵심 기법
- **감각운동 중심 5~7채널 최적화 (`5ch_PM` / `7ch_PM`)**: 전운동·일차 운동 피질 핵심 전극(`F3, F4, C3, Cz, C4` ± `P7, P8`)만 보존하여 전극 수 최대 **68.8% 감축**, 공분산 조건수 **882~2,896배**(정제 기준 9,550배) 안정화, 고유값 분해 $O(C^3)$ 연산량 **96.9% 절감**
- **공분산 안정화 및 특징 추출**: Oracle Approximating Shrinkage(**OAS**) + **Ensure-SPD** 정칙화, Regularized **CSP**($\lambda = 0.05$), **Riemannian Tangent Space(TS)**, Hybrid FB-Riemann+CSP
- **인과적 테스트 시점 적응 (Causal TTA)**: 미래 데이터와 정답 라벨을 전혀 참조하지 않고 과거 $1 \dots t$ 트라이얼만 사용하는 **CausalEA**(입력 공분산 백색화) + **CausalLogitCenter**(출력 로짓 영점 복원)

---

## 2. 주요 정량 결과 요약

| 검증 단계 | 데이터 규모 | 비교 기준 (16ch) | 제안 기법 (5~7ch + Causal TTA) | 통계적 유의성 |
|---|---|---:|---:|---|
| **자체 4인 오프라인 (LOSO)** | 4인, 798 트라이얼 | BA 70.77% / AUC 0.7433 | **BA 76.64% (+5.87%p) / AUC 0.8191** | 4명 전원 개선 |
| **자체 4인 실전 온라인 2×2 Ablation** | 4인, 50세션 (2,500 트라이얼) | Macro-F1 0.6746 | **Macro-F1 0.7423 (+10.0%)** | Wilcoxon $p = 2.85 \times 10^{-7}$ ($N=50$ 세션) |
| **자체 4인 실전 게임 제어율 (BA)** | 4인, 50세션 (2,500 트라이얼) | 현장 라이브 54.48% / 16ch 69.28% | **BA 74.66% (+20.19%p vs 라이브)** | 대응 t-검정 $p = 2.35 \times 10^{-7}$ ($N=50$ 세션) |
| **PhysioNet 외부 일반화 검증** | 100명 (S001~S100, 160 Hz) | BA 59.93% / Macro-F1 0.5933 | **BA 65.87% (+5.94%p) / Macro-F1 0.6577** *(단일 고정 7ch+TTA: 62.53%, $p=0.0302$)* | 74/100명 개선, Wilcoxon $p = 2.60 \times 10^{-7}$ |

---

## 3. 저장소 구조

```text
capstone_BCI/
├── README.md                          # 프로젝트 최종 문서
├── requirements.txt                   # Python 의존성 목록
├── ensure_spd.py                      # 공분산 행렬 SPD 정칙화 모듈
├── neuro_feedback3.py                 # 실시간 EEG 추론 및 Unity 연동 (기본)
├── neuro_feedback3_calibrated.py      # 실시간 EEG 추론 + 세션 캘리브레이션/안전관문
├── model/                             # 학습된 실시간 분류 모델 파일 (.joblib)
├── unity/                             # Unity 기반 실시간 BCI 뉴로피드백 게임 (Shelter Mind)
└── experiments/                       # 최종 보고서 실험·분석·통계 검증 코드 및 요약 결과
    ├── scripts/
    │   ├── all4_subjects_dataset.py           # 자체 4인 원시 EEG 로더 및 조건수·품질 분석
    │   ├── models_lib.py                      # 누수 방지 전처리(Clipper), OAS, Reg-CSP, TS 라이브러리
    │   ├── exp1_covariance_stability.py       # 16ch vs 5~7ch 공분산 조건수(κ) 분석
    │   ├── exp2_noise_snr_analysis.py         # 외곽 잡음(EOG/EMG/시각 알파파) 및 에너지 누설 분석
    │   ├── exp3_generalization_benchmark.py   # 오프라인 교차검증(LOSO/LORO/10-Fold CV) 벤치마크
    │   ├── exp4_scalability_and_latency.py    # 채널 압축 연산량 및 추론 지연 시간 측정
    │   ├── exp5_all4_subjects_optimization.py # 피험자별 몽타주·주파수·분류기 탐색
    │   ├── exp6_4subj_noise_and_online.py     # 4인 잡음 및 온라인 세션 평가
    │   ├── exp7_wmj_and_clean_max_boost.py    # 오프라인 고집중 코호트 성능 분석
    │   ├── exp8_ablation_and_channel_importance.py # 2×2 Ablation 및 채널 중요도 검증
    │   ├── fast_wmj_boost.py                  # 4인 오프라인 다중 몽타주 고속 교차검증
    │   ├── fast_oyj_online_v2.py              # 온라인 CausalEA + CausalLogitCenter 2×2 검증
    │   └── exp9*_physionet_*.py               # PhysioNet EEGBCI 100명 외부 일반화 2×2 검증
    └── results_csv/                           # 보고서 표·그래프에 사용된 실험 요약 CSV (14종)
```

> **참고 브랜치**: 실시간 FastAPI + WebSocket 백엔드 코드는 `research-backend` 브랜치에 별도 관리되고 있습니다.

---

## 4. 설치 및 실행 방법

### 4.1 환경 설치
```bash
# Python 3.10+ 가상환경 생성 및 활성화 후
pip install -r requirements.txt
```

### 4.2 PhysioNet 100명 외부 일반화 2×2 Ablation 재현 (공개 데이터 자동 다운로드)
`mne` 라이브러리를 통해 PhysioNet EEGBCI 데이터를 자동으로 내려받아 100명 외부 검증 결과를 그대로 재현할 수 있습니다.
```bash
python experiments/scripts/exp9e_physionet_100subj_2x2_ablation.py
```

### 4.3 실시간 EEG 추론 및 Unity 게임(Shelter Mind) 연동
1. Mentalab Explore Pro 장비 전원을 켜고 Bluetooth로 연결합니다(`Explore_DABP`).
2. `unity/` 프로젝트를 Unity Editor로 열어 실행합니다.
3. Python 실시간 추론 스크립트를 실행합니다:
```bash
python neuro_feedback3_calibrated.py -n Explore_DABP
```

### 4.4 자체 4인 오프라인·온라인 분석 스크립트 실행
자체 4인 피험자 원시 뇌파 CSV 파일은 연구 참여자 개인 생체신호 보호를 위해 저장소에 포함하지 않았으며, 요약 정량 결과는 `experiments/results_csv/`에 수록되어 있습니다. 원시 데이터 경로(`DATA_ROOT`)를 설정하면 `experiments/scripts/all4_subjects_dataset.py` 이하 스크립트를 순차 실행할 수 있습니다.

---

## 5. 연구 시각화 웹사이트 및 응용 시뮬레이션

- **GitHub 저장소**: https://github.com/hie0/capstone_BCI
- **연구 시각화 웹 대시보드 & 응용 시뮬레이션 (BCI 미니게임 · 스마트홈 · AAC 보조기기)**: https://capstone-bci-1r4x.vercel.app/
