# -*- coding: utf-8 -*-
"""
Step 3: 4-Subject Non-Motor CSP Noise Leakage, Cz 4-Class Orthogonality,
and WMJ Online 2-Session Evaluation (Zero-Shot & 20-Trial Same-Day Calibration).
"""
from __future__ import annotations

import pickle
import sys
import warnings
from pathlib import Path

import mne
import numpy as np
import pandas as pd
from mne.decoding import CSP
from scipy.signal import butter, iirnotch, sosfilt, tf2sos
from scipy.stats import pearsonr
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.metrics import balanced_accuracy_score, roc_auc_score

warnings.filterwarnings("ignore")
mne.set_log_level("ERROR")
sys.stdout.reconfigure(encoding="utf-8")

FS = 250.0
DATA_ROOT = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\data")
CACHE_4SUBJ = Path(
    r"C:\Users\hsshi\.gemini\antigravity\brain\91b970de-aab5-4767-8eff-5dba214c0abc\scratch\all4_subjects_clean_v1.pkl"
)
OUT_DIR = Path(__file__).resolve().parent / "results_4subj"
OUT_DIR.mkdir(parents=True, exist_ok=True)

CH_COLS = [f"ch{i}" for i in range(1, 17)]
IDX_7CH_T = [6, 7, 8, 9, 10, 11, 13]     # T7, C3, Cz, C4, T8, P7, P8
IDX_7CH_PM = [3, 4, 7, 8, 9, 11, 13]    # F3, F4, C3, Cz, C4, P7, P8
IDX_NON_MOTOR_PERIPH = [0, 1, 2, 5, 14, 15]  # Fp1, Fp2, F7, F8, O1, O2 (EOG + temple EMG + visual alpha)


def main():
    with open(CACHE_4SUBJ, "rb") as f:
        payload = pickle.load(f)
    records = payload["records"]
    n_pre = payload["n_pre"]

    # -------------------------------------------------------------------------
    # 1. 4-Subject Non-Motor Noise Weight Leakage in 16ch CSP & Cz Orthogonality
    # -------------------------------------------------------------------------
    print("=" * 80)
    print("1. 4-SUBJECT 16ch CSP NOISE WEIGHT LEAKAGE & Cz ORTHOGONALITY (N=3,009 Trials)")
    print("=" * 80)

    leak_rows = []
    cz_rows = []

    subj_band_win = {
        "WMJ": ("hi_mu_10_15", 0.0, 2.0),
        "OYJ": ("hi_mu_10_15", 0.0, 2.0),
        "KGE": ("extmu_8_15", 1.0, 2.5),
        "KHY": ("broad_8_40", 0.0, 0.5),
    }

    for subj in ["WMJ", "OYJ", "KGE", "KHY"]:
        bk, t0_s, t1_s = subj_band_win[subj]
        i0, i1 = n_pre + int(t0_s * FS), n_pre + int(t1_s * FS)
        s_recs = [r for r in records if r["subject"] == subj]

        # Session-level 16ch CSP non-motor energy leakage
        for sess in sorted(set(r["session"] for r in s_recs)):
            sess_recs = [r for r in s_recs if r["session"] == sess]
            X = np.stack([r["bands"][bk][:, i0:i1] for r in sess_recs], axis=0).astype(np.float64)
            y = np.array([r["label"] for r in sess_recs])
            csp = CSP(n_components=4, reg=0.02, log=True, norm_trace=True)
            csp.fit(X, y)
            # Top 4 spatial filters: filters_[:4, :] shape (4, 16)
            W = csp.filters_[:4, :]
            e_total = np.sum(W ** 2)
            e_non7_t = np.sum(W[:, [c for c in range(16) if c not in IDX_7CH_T]] ** 2) / e_total * 100.0
            e_non7_pm = np.sum(W[:, [c for c in range(16) if c not in IDX_7CH_PM]] ** 2) / e_total * 100.0
            e_periph6 = np.sum(W[:, IDX_NON_MOTOR_PERIPH] ** 2) / e_total * 100.0
            leak_rows.append({
                "subject": subj,
                "session": sess,
                "leak_outside_7chT_pct": e_non7_t,
                "leak_outside_7chPM_pct": e_non7_pm,
                "leak_periph_EOG_EMG_Occ_pct": e_periph6,
            })

        # Cz Orthogonality with Hand Lateralization Axis (log P_C4 - log P_C3)
        X_all = np.stack([r["bands"]["mu_8_13"][:, n_pre + 125 : n_pre + 500] for r in s_recs], axis=0).astype(np.float64)
        X_fix = np.stack([r["bands"]["mu_8_13"][:, 0 : 375] for r in s_recs], axis=0).astype(np.float64)
        erd = 10.0 * np.log10((np.mean(X_all ** 2, axis=2) + 1e-24) / (np.mean(X_fix ** 2, axis=2) + 1e-24))
        lat_axis = erd[:, 9] - erd[:, 7]  # C4 - C3 ERD
        cz_erd = erd[:, 8] - 0.5 * (erd[:, 7] + erd[:, 9])  # Local Laplacian Cz
        r_val, p_val = pearsonr(lat_axis, cz_erd)
        orth_pct = (1.0 - abs(r_val)) * 100.0
        cz_rows.append({
            "subject": subj,
            "n_trials": len(s_recs),
            "r_cz_vs_hand_lat": float(r_val),
            "p_val": float(p_val),
            "orthogonality_pct": float(orth_pct),
        })

    df_leak = pd.DataFrame(leak_rows)
    df_leak.to_csv(OUT_DIR / "csp_noise_leakage_4subjects.csv", index=False)
    print("\n--- 16ch CSP Non-Motor Filter Energy Leakage (%) by Subject ---")
    print(df_leak.groupby("subject")[["leak_outside_7chT_pct", "leak_outside_7chPM_pct", "leak_periph_EOG_EMG_Occ_pct"]].mean().to_string())

    df_cz = pd.DataFrame(cz_rows)
    df_cz.to_csv(OUT_DIR / "cz_orthogonality_4subjects.csv", index=False)
    print("\n--- Cz vs Hand Lateralization (C4-C3) Orthogonality Across 4 Subjects ---")
    print(df_cz.to_string(index=False))

    # -------------------------------------------------------------------------
    # 2. WMJ Online Sessions (wmj_online_1008_new_01 & wmj_online_1008_new_03)
    # -------------------------------------------------------------------------
    print("\n" + "=" * 80)
    print("2. WMJ REAL ONLINE SESSIONS EVALUATION (Zero-Shot & 20-Calib Adaptation)")
    print("=" * 80)

    b, a = iirnotch(60.0, 30.0, fs=FS)
    sos_notch = tf2sos(b, a)
    sos_10_15 = butter(4, [10.0, 15.0], btype="bandpass", fs=FS, output="sos")

    # Train Offline WMJ Reference Models (Curated 360 trials, 0-2.0s, 10-15Hz)
    wmj_off = [r for r in records if r["subject"] == "WMJ" and r["is_ref_curated"]]
    X_off_16 = np.stack([r["bands"]["hi_mu_10_15"][:, n_pre : n_pre + 500] for r in wmj_off], axis=0).astype(np.float64)
    y_off = np.array([r["label"] for r in wmj_off])

    online_rows = []
    for sname in ["wmj_online_1008_new_01", "wmj_online_1008_new_03"]:
        sdir = DATA_ROOT / "etc" / sname
        exg = pd.read_csv(list(sdir.glob("*ExG.csv"))[0])
        clog = pd.read_csv(list(sdir.glob("*calibration_trial_log.csv"))[0])
        olog = pd.read_csv(list(sdir.glob("*online_trial_log.csv"))[0])

        raw_uv = exg[CH_COLS].to_numpy(dtype=np.float64)
        filt = sosfilt(sos_10_15, sosfilt(sos_notch, raw_uv, axis=0), axis=0)

        # Extract 20 calibration epochs [0, 2.0s] and 40 online epochs [0, 2.0s]
        Xc_list, yc_list = [], []
        for row in clog.itertuples():
            st = int(row.calibration_cue_stream_sample)
            if st + 500 <= len(filt):
                Xc_list.append(filt[st : st + 500].T)
                yc_list.append(0 if row.target_direction == "LEFT" else 1)
        Xc_16 = np.stack(Xc_list, axis=0)
        yc = np.array(yc_list)

        Xo_list, yo_list = [], []
        for row in olog.itertuples():
            st = int(row.classification_onset_stream_sample)
            if st + 500 <= len(filt):
                Xo_list.append(filt[st : st + 500].T)
                yo_list.append(0 if row.target_direction == "LEFT" else 1)
        Xo_16 = np.stack(Xo_list, axis=0)
        yo = np.array(yo_list)

        for mname, ch_idx in [("16ch_NoCAR", list(range(16))), ("7ch_T_NoCAR", IDX_7CH_T), ("7ch_PM_NoCAR", IDX_7CH_PM)]:
            # A) Zero-shot from offline 360 trials
            csp_zs = CSP(n_components=4, reg=0.05, log=True, norm_trace=True)
            f_off = csp_zs.fit_transform(X_off_16[:, ch_idx, :], y_off)
            lda_zs = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(f_off, y_off)
            prob_zs = lda_zs.predict_proba(csp_zs.transform(Xo_16[:, ch_idx, :]))[:, 1]

            # B) Same-day 20-trial calibration only!
            csp_cal = CSP(n_components=4, reg=0.05, log=True, norm_trace=True)
            f_cal = csp_cal.fit_transform(Xc_16[:, ch_idx, :], yc)
            lda_cal = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(f_cal, yc)
            prob_cal = lda_cal.predict_proba(csp_cal.transform(Xo_16[:, ch_idx, :]))[:, 1]

            online_rows.append({
                "session": sname,
                "montage": mname,
                "zeroshot_auc": roc_auc_score(yo, prob_zs),
                "zeroshot_bacc": balanced_accuracy_score(yo, (prob_zs >= 0.5).astype(int)),
                "calib20_auc": roc_auc_score(yo, prob_cal),
                "calib20_bacc": balanced_accuracy_score(yo, (prob_cal >= 0.5).astype(int)),
            })

    df_on = pd.DataFrame(online_rows)
    df_on.to_csv(OUT_DIR / "wmj_online_evaluation.csv", index=False)
    print(df_on.to_string(index=False))


if __name__ == "__main__":
    main()
