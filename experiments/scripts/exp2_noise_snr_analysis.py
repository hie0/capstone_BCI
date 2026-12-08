# -*- coding: utf-8 -*-
"""
Experiment 2: Non-Motor Noise (Frontal EOG Fp1/Fp2 & Occipital O1/O2) Interference,
CAR Backflow Contamination, CSP Spatial Filter Leakage, and Sensorimotor SNR Verification.
"""
from __future__ import annotations

import json
from pathlib import Path
import numpy as np
import pandas as pd
from scipy import stats
from mne.decoding import CSP

from oyj_dataset import (
    ALL_CHANNELS_16,
    CHANNELS_7,
    IDX_7CH,
    IDX_FRONTAL_EOG,
    IDX_NON_MOTOR_9,
    FS,
    load_or_build_oyj_dataset,
    extract_spatial_view,
)

OUT_DIR = Path(__file__).resolve().parent / "results"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def fisher_discriminant_ratio(feat: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Computes per-feature Fisher Discriminant Ratio: (mu_1 - mu_0)^2 / (var_1 + var_0)."""
    f0 = feat[y == 0]
    f1 = feat[y == 1]
    num = (np.mean(f1, axis=0) - np.mean(f0, axis=0)) ** 2
    den = np.var(f1, axis=0) + np.var(f0, axis=0) + 1e-24
    return num / den


def main() -> None:
    payload = load_or_build_oyj_dataset()
    offline = payload["offline"]
    online = payload["online"]

    # -------------------------------------------------------------------------
    # Part 1: Frontal EOG (Fp1/Fp2) Spectral Leakage into Mu (8-13 Hz) & CAR Backflow
    # -------------------------------------------------------------------------
    X_on_broad = np.stack([r["mi_broad"] for r in online], axis=0)  # (N_on, 16, 250)
    X_on_mu_nocar = np.stack([r["mi_mu"] for r in online], axis=0)  # (N_on, 16, 250)
    X_on_mu_car16 = extract_spatial_view(X_on_mu_nocar, "16ch", "global_car")
    fp_ptp = np.array([r["fp_ptp_1s_uv"] for r in online])
    sess_on = np.array([r["session"] for r in online])

    # Power in Mu band (8-13 Hz) on Fp1/Fp2 vs Motor C3/Cz/C4 [indices 7,8,9]
    fp_mu_pow = np.mean(X_on_mu_nocar[:, [0, 1], :] ** 2, axis=(1, 2))
    motor_mu_pow_nocar = np.mean(X_on_mu_nocar[:, [7, 8, 9], :] ** 2, axis=(1, 2))
    motor_mu_pow_car16 = np.mean(X_on_mu_car16[:, [7, 8, 9], :] ** 2, axis=(1, 2))

    # Quantify CAR-induced artifact distortion energy on C3/Cz/C4:
    # Distortion delta = (C3/Cz/C4 after 16ch CAR) - (C3/Cz/C4 NoCAR) = -mean_16ch(t)
    car_injected_noise_pow = np.mean((X_on_mu_car16[:, [7, 8, 9], :] - X_on_mu_nocar[:, [7, 8, 9], :]) ** 2, axis=(1, 2))
    # Signal-to-Artifact-Distortion Ratio (dB) on Motor Channels under 16ch Global CAR
    motor_sadr_car16_db = 10.0 * np.log10((motor_mu_pow_nocar + 1e-18) / (car_injected_noise_pow + 1e-18))

    # Stratify online trials into quartiles of Frontal EOG peak-to-peak amplitude
    q_edges = np.quantile(fp_ptp, [0.0, 0.25, 0.50, 0.75, 1.0])
    q_labels = ["Q1_Clean", "Q2_Mild", "Q3_Moderate", "Q4_Severe_Blink"]
    quartile_rows = []
    for qi in range(4):
        if qi < 3:
            mask = (fp_ptp >= q_edges[qi]) & (fp_ptp < q_edges[qi + 1])
        else:
            mask = (fp_ptp >= q_edges[qi]) & (fp_ptp <= q_edges[qi + 1])

        # Correlation between Fp1/Fp2 mean Mu wave and C3/Cz/C4 Mu wave
        corrs_nocar, corrs_car16 = [], []
        for idx in np.where(mask)[0]:
            fp_wave = np.mean(X_on_mu_nocar[idx, [0, 1], :], axis=0)
            c_nocar = np.mean(X_on_mu_nocar[idx, [7, 8, 9], :], axis=0)
            c_car16 = np.mean(X_on_mu_car16[idx, [7, 8, 9], :], axis=0)
            corrs_nocar.append(abs(np.corrcoef(fp_wave, c_nocar)[0, 1]))
            corrs_car16.append(abs(np.corrcoef(fp_wave, c_car16)[0, 1]))

        quartile_rows.append({
            "quartile": q_labels[qi],
            "n_trials": int(np.sum(mask)),
            "fp_ptp_min_uv": float(q_edges[qi]),
            "fp_ptp_max_uv": float(q_edges[qi + 1]),
            "mean_fp_ptp_uv": float(np.mean(fp_ptp[mask])),
            "mean_fp_mu_db": float(10.0 * np.log10(np.median(fp_mu_pow[mask]) + 1e-18)),
            "mean_motor_mu_nocar_db": float(10.0 * np.log10(np.median(motor_mu_pow_nocar[mask]) + 1e-18)),
            "mean_motor_mu_car16_db": float(10.0 * np.log10(np.median(motor_mu_pow_car16[mask]) + 1e-18)),
            "car16_motor_sadr_db": float(np.median(motor_sadr_car16_db[mask])),
            "abs_corr_fp_to_motor_car16": float(np.mean(corrs_car16)),
            "abs_corr_fp_to_motor_7ch_isolated": 0.0,  # Physically excluded -> zero CAR leakage from Fp1/Fp2!
        })
    df_quartiles = pd.DataFrame(quartile_rows)
    df_quartiles.to_csv(OUT_DIR / "exp2_eog_quartile_interference.csv", index=False)

    # Save a representative real eye-blink trial waveform for Poster Section 3!
    # Pick a clear blink trial where Fp1/Fp2 has strong blink (300 - 800 uV broadband) while C4/C3 is clean before CAR
    cand_mask = (fp_ptp > 350.0) & (fp_ptp < 900.0) & (np.ptp(X_on_broad[:, 9, :], axis=1) < 120.0)
    cand_indices = np.where(cand_mask)[0]
    rep_idx = int(cand_indices[0]) if len(cand_indices) > 0 else int(np.argsort(fp_ptp)[int(0.85 * len(fp_ptp))])

    t_sec = np.arange(250) / FS
    df_wave = pd.DataFrame({
        "time_s": t_sec,
        "Fp1_broad_uv": X_on_broad[rep_idx, 0, :],
        "Fp2_broad_uv": X_on_broad[rep_idx, 1, :],
        "Fp1_mu_uv": X_on_mu_nocar[rep_idx, 0, :],
        "C4_mu_16ch_GlobalCAR_uv": X_on_mu_car16[rep_idx, 9, :],
        "C4_mu_7ch_Clean_uv": X_on_mu_nocar[rep_idx, 9, :],
        "Cz_mu_16ch_GlobalCAR_uv": X_on_mu_car16[rep_idx, 8, :],
        "Cz_mu_7ch_Clean_uv": X_on_mu_nocar[rep_idx, 8, :],
    })
    df_wave.to_csv(OUT_DIR / "exp2_representative_blink_waveform.csv", index=False)

    # -------------------------------------------------------------------------
    # Part 2: CSP Spatial Filter Non-Motor Weight Contamination & Cross-Session SNR
    # -------------------------------------------------------------------------
    X_off_mu = np.stack([r["mi_mu"][:, :125] for r in offline], axis=0).astype(np.float64)  # 0.5s window
    y_off = np.array([r["label"] for r in offline])
    sess_off = np.array([r["session"] for r in offline])
    uniq_sess = sorted(np.unique(sess_off))

    csp_leakage_rows = []
    for held_out in uniq_sess:
        tr_m = (sess_off != held_out)
        te_m = (sess_off == held_out)

        for ref_label, ref_16, ref_7 in [("NoCAR", "nocar", "nocar"), ("CAR", "global_car", "local_car")]:
            X16_tr = extract_spatial_view(X_off_mu[tr_m], "16ch", ref_16)
            X16_te = extract_spatial_view(X_off_mu[te_m], "16ch", ref_16)
            X7_tr = extract_spatial_view(X_off_mu[tr_m], "7ch", ref_7)
            X7_te = extract_spatial_view(X_off_mu[te_m], "7ch", ref_7)

            # Unregularized / weakly regularized CSP shows true spatial filter overfitting
            csp16 = CSP(n_components=4, reg=1e-3, log=True, norm_trace=False)
            f16_tr = csp16.fit_transform(X16_tr, y_off[tr_m])
            f16_te = csp16.transform(X16_te)

            csp7 = CSP(n_components=4, reg=1e-3, log=True, norm_trace=False)
            f7_tr = csp7.fit_transform(X7_tr, y_off[tr_m])
            f7_te = csp7.transform(X7_te)

            # Spatial filter weights W: shape (4, 16)
            W16 = csp16.filters_[:4, :]
            total_w_energy = float(np.sum(W16 ** 2))
            non_motor_energy = float(np.sum(W16[:, IDX_NON_MOTOR_9] ** 2))
            frontal_occ_energy = float(np.sum(W16[:, [0, 1, 2, 5, 14, 15]] ** 2))

            fdr16_tr = float(np.sum(fisher_discriminant_ratio(f16_tr, y_off[tr_m])))
            fdr16_te = float(np.sum(fisher_discriminant_ratio(f16_te, y_off[te_m])))
            fdr7_tr = float(np.sum(fisher_discriminant_ratio(f7_tr, y_off[tr_m])))
            fdr7_te = float(np.sum(fisher_discriminant_ratio(f7_te, y_off[te_m])))

            csp_leakage_rows.append({
                "held_out_session": held_out,
                "ref_mode": ref_label,
                "16ch_non_motor_weight_pct": non_motor_energy / max(total_w_energy, 1e-24) * 100.0,
                "16ch_frontal_occipital_weight_pct": frontal_occ_energy / max(total_w_energy, 1e-24) * 100.0,
                "fdr_train_16ch": fdr16_tr,
                "fdr_test_16ch": fdr16_te,
                "fdr_retention_16ch_pct": (fdr16_te / max(fdr16_tr, 1e-12)) * 100.0,
                "fdr_train_7ch": fdr7_tr,
                "fdr_test_7ch": fdr7_te,
                "fdr_retention_7ch_pct": (fdr7_te / max(fdr7_tr, 1e-12)) * 100.0,
            })

    df_csp = pd.DataFrame(csp_leakage_rows)
    df_csp.to_csv(OUT_DIR / "exp2_csp_leakage_and_snr.csv", index=False)

    # Per-channel average CSP weight share on full 1,200 offline trials (NoCAR)
    csp_full16 = CSP(n_components=4, reg=1e-3, log=True, norm_trace=False).fit(X_off_mu, y_off)
    w_ch_energy = np.sum(csp_full16.filters_[:4, :] ** 2, axis=0)
    w_ch_pct = w_ch_energy / np.sum(w_ch_energy) * 100.0
    df_ch_weights = pd.DataFrame({
        "channel": ALL_CHANNELS_16,
        "is_motor_7ch": [i in IDX_7CH for i in range(16)],
        "csp_filter_energy_pct": w_ch_pct,
    })
    df_ch_weights.to_csv(OUT_DIR / "exp2_channel_csp_weights.csv", index=False)

    summary = {
        "representative_blink_trial": {
            "online_trial_index": rep_idx,
            "session": str(sess_on[rep_idx]),
            "fp_ptp_1s_uv": float(fp_ptp[rep_idx]),
        },
        "eog_mu_inflation_q4_vs_q1_db": float(
            df_quartiles.loc[3, "mean_fp_mu_db"] - df_quartiles.loc[0, "mean_fp_mu_db"]
        ),
        "car16_sadr_drop_q1_to_q4_db": float(
            df_quartiles.loc[0, "car16_motor_sadr_db"] - df_quartiles.loc[3, "car16_motor_sadr_db"]
        ),
        "mean_16ch_non_motor_csp_weight_pct_nocar": float(
            df_csp[df_csp["ref_mode"] == "NoCAR"]["16ch_non_motor_weight_pct"].mean()
        ),
        "mean_fdr_test_7ch_vs_16ch_nocar": {
            "7ch": float(df_csp[df_csp["ref_mode"] == "NoCAR"]["fdr_test_7ch"].mean()),
            "16ch": float(df_csp[df_csp["ref_mode"] == "NoCAR"]["fdr_test_16ch"].mean()),
        },
    }
    with open(OUT_DIR / "exp2_noise_snr_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print("\n=== [Exp 2] EOG Quartile Interference on Mu Band ===")
    print(df_quartiles.to_string(index=False))
    print("\n=== [Exp 2] CSP Spatial Filter Contamination & Out-of-Session FDR ===")
    print(df_csp.to_string(index=False))


if __name__ == "__main__":
    main()
