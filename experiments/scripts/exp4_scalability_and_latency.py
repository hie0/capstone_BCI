# -*- coding: utf-8 -*-
"""
Experiment 4: Scalability (30%) Analysis
1) Cz-Anchored 4-Class Expansion Readiness (Rest vs Active SMR Reactivity & Lateral Independence)
2) Real-Time Computational Complexity & Wall-Clock Latency Profiling (16ch vs 7ch, 0.5s Window)
"""
from __future__ import annotations

import json
import time
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.signal import sosfilt
from sklearn.metrics import roc_auc_score

from oyj_dataset import (
    ALL_CHANNELS_16,
    CHANNELS_7,
    FS,
    IDX_7CH,
    SOS_MU,
    SOS_NOTCH60,
    extract_spatial_view,
    load_or_build_oyj_dataset,
)
from models_lib import (
    build_csp_lda_pipeline,
    build_fb_riemann_ts_pipeline,
    build_riemann_ts_pipeline,
)

OUT_DIR = Path(__file__).resolve().parent / "results"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def main() -> None:
    payload = load_or_build_oyj_dataset()
    offline = payload["offline"]

    # =========================================================================
    # PART 1: Cz Electrode Neurophysiological Readiness for 4-Class Control
    #         (Left / Right / Feet-Forward / Rest-Stop)
    # =========================================================================
    pre_mu = np.stack([r["pre_mu"] for r in offline], axis=0)            # (1134, 16, 125) [-0.5s, 0.0s]
    mi_mu = np.stack([r["mi_mu"][:, 125:375] for r in offline], axis=0)  # (1134, 16, 250) [+0.5s, +1.5s]
    pre_smr = np.stack([r["pre_smr"] for r in offline], axis=0)
    mi_smr = np.stack([r["mi_smr"][:, 125:375] for r in offline], axis=0)
    y_lr = np.array([r["label"] for r in offline], dtype=np.int64)

    p_pre_mu = np.mean(pre_mu ** 2, axis=2)  # (1134, 16)
    p_mi_mu = np.mean(mi_mu ** 2, axis=2)    # (1134, 16)
    erd_mu_db = 10.0 * np.log10((p_mi_mu + 1e-18) / (p_pre_mu + 1e-18))

    p_pre_smr = np.mean(pre_smr ** 2, axis=2)
    p_mi_smr = np.mean(mi_smr ** 2, axis=2)

    # Lateral dipole index: log(P_C4) - log(P_C3) [indices 9 and 7]
    lat_dipole = np.log10(p_mi_mu[:, 9] + 1e-18) - np.log10(p_mi_mu[:, 7] + 1e-18)

    ch_rows = []
    for c_idx, c_name in enumerate(ALL_CHANNELS_16):
        # Task (Active MI) vs Rest (Pre-cue Baseline) single-channel separability AUC
        y_state = np.concatenate([np.zeros(len(offline)), np.ones(len(offline))])
        scores_mu = np.concatenate([np.log10(p_pre_mu[:, c_idx] + 1e-18), np.log10(p_mi_mu[:, c_idx] + 1e-18)])
        auc_state = float(roc_auc_score(y_state, scores_mu))
        auc_state_sym = max(auc_state, 1.0 - auc_state)

        auc_lr = float(roc_auc_score(y_lr, np.log10(p_mi_mu[:, c_idx] + 1e-18)))
        auc_lr_sym = max(auc_lr, 1.0 - auc_lr)

        # Correlation with C4-C3 lateralized hand dipole (orthogonality check!)
        corr_with_lateral = float(np.corrcoef(np.log10(p_mi_mu[:, c_idx] + 1e-18), lat_dipole)[0, 1])

        # Temporal waveform correlation with C3 & C4 in Mu band
        mean_abs_wave_corr_c3 = float(np.mean([abs(np.corrcoef(mi_mu[i, c_idx], mi_mu[i, 7])[0, 1]) for i in range(0, len(offline), 5)]))
        mean_abs_wave_corr_c4 = float(np.mean([abs(np.corrcoef(mi_mu[i, c_idx], mi_mu[i, 9])[0, 1]) for i in range(0, len(offline), 5)]))

        ch_rows.append({
            "channel": c_name,
            "in_7ch": c_idx in IDX_7CH,
            "median_erd_mu_db": float(np.median(erd_mu_db[:, c_idx])),
            "rest_vs_mi_auc": auc_state_sym,
            "left_vs_right_auc": auc_lr_sym,
            "corr_with_C4_minus_C3_dipole": corr_with_lateral,
            "orthogonality_to_hand_dipole_pct": (1.0 - abs(corr_with_lateral)) * 100.0,
            "mean_abs_wave_corr_C3": mean_abs_wave_corr_c3,
            "mean_abs_wave_corr_C4": mean_abs_wave_corr_c4,
        })

    df_cz = pd.DataFrame(ch_rows)
    df_cz.to_csv(OUT_DIR / "exp4_cz_4class_readiness.csv", index=False)

    # =========================================================================
    # PART 2: Theoretical Complexity & Empirical Real-Time Latency Benchmark
    #         (0.5s Window = 125 samples @ 250 Hz)
    # =========================================================================
    T = 125
    C16, C7 = 16, 7

    # Theoretical operation counts per 0.5s sliding window
    complexity_table = [
        {
            "stage": "1_IIR_Filtering_sosfilt",
            "formula": "O(C * T * N_sections)",
            "ops_16ch": C16 * T * 4,
            "ops_7ch": C7 * T * 4,
            "reduction_pct": (1.0 - (C7 / C16)) * 100.0,
        },
        {
            "stage": "2_Sample_Covariance_XXT",
            "formula": "C*(C+1)/2 * T",
            "ops_16ch": (C16 * (C16 + 1) // 2) * T,
            "ops_7ch": (C7 * (C7 + 1) // 2) * T,
            "reduction_pct": (1.0 - (C7 * (C7 + 1)) / (C16 * (C16 + 1))) * 100.0,
        },
        {
            "stage": "3_Spatial_Filter_Projection_WX",
            "formula": "C^2 * T",
            "ops_16ch": (C16 ** 2) * T,
            "ops_7ch": (C7 ** 2) * T,
            "reduction_pct": (1.0 - (C7 ** 2) / (C16 ** 2)) * 100.0,
        },
        {
            "stage": "4_Eigen_SPD_Decomposition",
            "formula": "O(C^3)",
            "ops_16ch": C16 ** 3,
            "ops_7ch": C7 ** 3,
            "reduction_pct": (1.0 - (C7 ** 3) / (C16 ** 3)) * 100.0,
        },
        {
            "stage": "5_Tangent_Space_Feature_Dim",
            "formula": "C*(C+1)/2",
            "ops_16ch": C16 * (C16 + 1) // 2,
            "ops_7ch": C7 * (C7 + 1) // 2,
            "reduction_pct": (1.0 - (C7 * (C7 + 1)) / (C16 * (C16 + 1))) * 100.0,
        },
    ]
    df_comp = pd.DataFrame(complexity_table)
    df_comp.to_csv(OUT_DIR / "exp4_theoretical_complexity.csv", index=False)

    # Empirical Wall-Clock Timing (3,000 single-window real-time inference calls + 100 online 20-trial calibration fits)
    X16_tr = extract_spatial_view(np.stack([r["mi_mu"][:, :125] for r in offline[:300]]), "16ch", "nocar")
    X7_tr = extract_spatial_view(np.stack([r["mi_mu"][:, :125] for r in offline[:300]]), "7ch", "nocar")
    X16_fb_tr = extract_spatial_view(np.stack([r["mi_fb3"][:, :, :125] for r in offline[:300]]), "16ch", "nocar")
    X7_fb_tr = extract_spatial_view(np.stack([r["mi_fb3"][:, :, :125] for r in offline[:300]]), "7ch", "nocar")
    y_sub = y_lr[:300]

    raw_chunk_16 = offline[0]["mi_raw_unfilt"][:, :125].T.astype(np.float64)  # (125, 16)
    raw_chunk_7 = raw_chunk_16[:, IDX_7CH].copy()

    timing_rows = []
    n_infer = 2000

    for label, pipe_builder, X16_data, X7_data, is_fb in [
        ("CovCSP_OAS_sLDA", lambda: build_csp_lda_pipeline(4, "oas", True, "auto"), X16_tr, X7_tr, False),
        ("Riemann_TS_LogReg", lambda: build_riemann_ts_pipeline("oas", True, "riemann", "logreg"), X16_tr, X7_tr, False),
        ("FB_Riemann_TS_LogReg", lambda: build_fb_riemann_ts_pipeline("oas", True, "logreg"), X16_fb_tr, X7_fb_tr, True),
    ]:
        m16 = pipe_builder().fit(X16_data, y_sub)
        m7 = pipe_builder().fit(X7_data, y_sub)

        # Warmup
        for _ in range(30):
            _ = m16.predict_proba(X16_data[:1])
            _ = m7.predict_proba(X7_data[:1])

        t16_list, t7_list = [], []
        for i in range(n_infer):
            idx_one = i % len(X16_data)
            t0 = time.perf_counter()
            f16 = sosfilt(SOS_MU, sosfilt(SOS_NOTCH60, raw_chunk_16, axis=0), axis=0)
            _ = m16.predict_proba(X16_data[idx_one : idx_one + 1])
            t16_list.append((time.perf_counter() - t0) * 1e6)  # microseconds

            t0 = time.perf_counter()
            f7 = sosfilt(SOS_MU, sosfilt(SOS_NOTCH60, raw_chunk_7, axis=0), axis=0)
            _ = m7.predict_proba(X7_data[idx_one : idx_one + 1])
            t7_list.append((time.perf_counter() - t0) * 1e6)

        # Online 20-trial calibration fit latency (ms)
        fit16_ms, fit7_ms = [], []
        for r_i in range(40):
            t0 = time.perf_counter()
            _ = pipe_builder().fit(X16_data[:40], y_sub[:40])
            fit16_ms.append((time.perf_counter() - t0) * 1e3)

            t0 = time.perf_counter()
            _ = pipe_builder().fit(X7_data[:40], y_sub[:40])
            fit7_ms.append((time.perf_counter() - t0) * 1e3)

        timing_rows.append({
            "pipeline": label,
            "infer_mean_16ch_us": float(np.mean(t16_list)),
            "infer_p99_16ch_us": float(np.percentile(t16_list, 99)),
            "infer_mean_7ch_us": float(np.mean(t7_list)),
            "infer_p99_7ch_us": float(np.percentile(t7_list, 99)),
            "infer_speedup_pct": float((1.0 - np.mean(t7_list) / np.mean(t16_list)) * 100.0),
            "calib20_fit_16ch_ms": float(np.mean(fit16_ms)),
            "calib20_fit_7ch_ms": float(np.mean(fit7_ms)),
            "calib20_fit_reduction_pct": float((1.0 - np.mean(fit7_ms) / np.mean(fit16_ms)) * 100.0),
        })

    df_time = pd.DataFrame(timing_rows)
    df_time.to_csv(OUT_DIR / "exp4_empirical_latency.csv", index=False)

    print("\n=== [Exp 4] Cz 4-Class Readiness (7ch Electrodes) ===")
    print(df_cz[df_cz["in_7ch"]].to_string(index=False))
    print("\n=== [Exp 4] Theoretical Complexity Reductions (16ch -> 7ch) ===")
    print(df_comp.to_string(index=False))
    print("\n=== [Exp 4] Empirical Real-Time Latency (0.5s Window) ===")
    print(df_time.to_string(index=False))


if __name__ == "__main__":
    main()
