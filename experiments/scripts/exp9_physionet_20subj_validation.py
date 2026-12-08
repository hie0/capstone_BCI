# -*- coding: utf-8 -*-
"""
External Validation on Public Benchmark: PhysioNet EEGBCI (20 Subjects: S001~S020)
Evaluates:
  1. Covariance Condition Number (kappa) on short 0.5s windows: 16ch vs 5ch_PM_Core vs 7ch_PM (+ OAS)
  2. Strict 0%-Leakage Leave-One-Run-Out (LORO: Runs 4, 8, 12) & 5-Fold Stratified CV:
     - 16ch Baseline (Standard CSP + LDA)
     - 5ch_PM_Core (F3, F4, C3, Cz, C4) + OAS + Riemannian TS / Reg-CSP
     - 7ch_PM (F3, F4, C3, Cz, C4, P7, P8) + OAS + Riemannian TS / FB-TS
"""
from __future__ import annotations

import os
import sys
import time
import warnings
from pathlib import Path

import mne
import numpy as np
import pandas as pd
from pyriemann.estimation import Covariances
from pyriemann.tangentspace import TangentSpace
from pyriemann.utils.mean import mean_riemann
from scipy.linalg import fractional_matrix_power, inv
from scipy.signal import butter, sosfiltfilt
from scipy.stats import ttest_rel, wilcoxon
from sklearn.covariance import oas
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import balanced_accuracy_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

warnings.filterwarnings("ignore")
mne.set_log_level("ERROR")
sys.stdout.reconfigure(encoding="utf-8")

OUT_DIR = Path(__file__).resolve().parent.parent / "results_csv"
OUT_DIR.mkdir(parents=True, exist_ok=True)

CH_16 = [
    "Fp1", "Fp2", "F7", "F3", "F4", "F8",
    "T7", "C3", "Cz", "C4", "T8",
    "P7", "Pz", "P8", "O1", "O2",
]
CH_5_PM = ["F3", "F4", "C3", "Cz", "C4"]
CH_7_PM = ["F3", "F4", "C3", "Cz", "C4", "P7", "P8"]

IDX_5 = [CH_16.index(c) for c in CH_5_PM]
IDX_7 = [CH_16.index(c) for c in CH_7_PM]

RUNS = [4, 8, 12]  # Left fist (T1) vs Right fist (T2) Motor Imagery
N_SUBJECTS = 20


def bandpass_epoch(X: np.ndarray, low: float, high: float, fs: float) -> np.ndarray:
    sos = butter(4, [low, high], btype="bandpass", fs=fs, output="sos")
    return sosfiltfilt(sos, X, axis=-1)


def compute_covs(X: np.ndarray, reg: str = "oas") -> np.ndarray:
    covs = []
    for i in range(X.shape[0]):
        seg = X[i]  # (C, T)
        if reg == "oas":
            c, _ = oas(seg.T, assume_centered=False)
        else:
            c = np.cov(seg)
        # Ensure SPD
        eigvals, eigvecs = np.linalg.eigh(c)
        eigvals = np.maximum(eigvals, 1e-10)
        c = (eigvecs * eigvals) @ eigvecs.T
        covs.append(c)
    return np.asarray(covs)


def apply_ea(covs: np.ndarray, ref_mat: np.ndarray | None = None):
    """Euclidean Alignment (unsupervised covariance centering). Zero label usage."""
    if ref_mat is None:
        mean_cov = np.mean(covs, axis=0)
        eigvals, eigvecs = np.linalg.eigh(mean_cov)
        eigvals = np.maximum(eigvals, 1e-10)
        ref_mat = (eigvecs * (eigvals ** -0.5)) @ eigvecs.T
    aligned = np.einsum("ij,njk,kl->nil", ref_mat, covs, ref_mat)
    return aligned, ref_mat


def fit_csp(covs: np.ndarray, y: np.ndarray, n_components: int = 4) -> np.ndarray:
    c0 = np.mean(covs[y == 0], axis=0)
    c1 = np.mean(covs[y == 1], axis=0)
    c0 = c0 / np.trace(c0)
    c1 = c1 / np.trace(c1)
    composite = c0 + c1
    eigvals, eigvecs = np.linalg.eigh(composite)
    eigvals = np.maximum(eigvals, 1e-10)
    whitening = (eigvecs * (eigvals ** -0.5)) @ eigvecs.T
    s0 = whitening @ c0 @ whitening.T
    evals, evecs = np.linalg.eigh(s0)
    order = np.argsort(evals)[::-1]
    evecs = evecs[:, order]
    k = min(n_components // 2, evecs.shape[1] // 2)
    sel = np.concatenate([np.arange(k), np.arange(evecs.shape[1] - k, evecs.shape[1])])
    W = evecs[:, sel].T @ whitening
    return W


def csp_features(covs: np.ndarray, W: np.ndarray) -> np.ndarray:
    feats = []
    for c in covs:
        var = np.diag(W @ c @ W.T)
        var = np.maximum(var, 1e-12)
        feats.append(np.log(var / np.sum(var)))
    return np.asarray(feats)


def load_subject_data(subj_id: int):
    files = mne.datasets.eegbci.load_data(subj_id, RUNS, update_path=False)
    X_runs, y_runs, r_runs = [], [], []
    fs = 160.0
    for r_idx, fpath in enumerate(files):
        raw = mne.io.read_raw_edf(fpath, preload=True)
        mne.datasets.eegbci.standardize(raw)
        raw.pick_channels(CH_16, ordered=True)
        fs = float(raw.info["sfreq"])
        events, event_id = mne.events_from_annotations(raw)
        picked_ids = {k: v for k, v in event_id.items() if k in ("T1", "T2")}
        epochs = mne.Epochs(
            raw, events, event_id=picked_ids,
            tmin=0.5, tmax=3.5, baseline=None, preload=True
        )
        X = epochs.get_data() * 1e6  # to microvolts
        labels = epochs.events[:, -1]
        y = (labels == picked_ids["T2"]).astype(int)
        X_runs.append(X)
        y_runs.append(y)
        r_runs.append(np.full(len(y), r_idx))
    return (
        np.concatenate(X_runs, axis=0),
        np.concatenate(y_runs, axis=0),
        np.concatenate(r_runs, axis=0),
        fs,
    )


def eval_condition_numbers(X_raw: np.ndarray, fs: float):
    """Evaluate 0.5s window covariance condition number (kappa)."""
    X_bp = bandpass_epoch(X_raw, 8.0, 30.0, fs)
    win = int(0.5 * fs)  # 80 samples at 160Hz
    X_short = X_bp[:, :, :win]

    def get_kappas(X_sub, reg):
        covs = compute_covs(X_sub, reg=reg)
        kappas = [np.linalg.cond(c) for c in covs]
        return float(np.median(kappas)), float(np.mean(np.array(kappas) > 1e4) * 100.0)

    k16_raw, ill16 = get_kappas(X_short, "sample")
    k5_raw, ill5 = get_kappas(X_short[:, IDX_5, :], "sample")
    k5_oas, ill5_oas = get_kappas(X_short[:, IDX_5, :], "oas")
    k7_oas, ill7_oas = get_kappas(X_short[:, IDX_7, :], "oas")
    return k16_raw, ill16, k5_raw, ill5, k5_oas, ill5_oas, k7_oas, ill7_oas


def eval_models_loro_and_cv(X_raw: np.ndarray, y: np.ndarray, runs: np.ndarray, fs: float):
    """Strict 0%-leakage LORO and 5-Fold Stratified CV."""
    # Pre-filter narrow/wide bands (bandpass is strictly per-trial causal/independent of labels)
    X_wb = bandpass_epoch(X_raw, 8.0, 30.0, fs)
    X_mu = bandpass_epoch(X_raw, 8.0, 14.0, fs)
    X_be = bandpass_epoch(X_raw, 14.0, 26.0, fs)

    cov16_s = compute_covs(X_wb, reg="sample")
    cov5_oas = compute_covs(X_wb[:, IDX_5, :], reg="oas")
    cov7_oas = compute_covs(X_wb[:, IDX_7, :], reg="oas")

    # Filter-bank covs for 7ch
    cov7_mu = compute_covs(X_mu[:, IDX_7, :], reg="oas")
    cov7_be = compute_covs(X_be[:, IDX_7, :], reg="oas")
    cov5_mu = compute_covs(X_mu[:, IDX_5, :], reg="oas")
    cov5_be = compute_covs(X_be[:, IDX_5, :], reg="oas")

    def run_splits(splits):
        p_16_csp, p_5_csp, p_5_ts, p_7_ts, p_7_fb_ea, y_true = [], [], [], [], [], []
        for tr, te in splits:
            y_tr, y_te = y[tr], y[te]
            y_true.extend(y_te)

            # 1. 16ch Baseline: Sample Cov + CSP + LDA
            W16 = fit_csp(cov16_s[tr], y_tr, n_components=4)
            f16_tr, f16_te = csp_features(cov16_s[tr], W16), csp_features(cov16_s[te], W16)
            lda16 = LinearDiscriminantAnalysis().fit(f16_tr, y_tr)
            p_16_csp.extend(lda16.predict_proba(f16_te)[:, 1])

            # 2. 5ch Reg-CSP + LDA
            W5 = fit_csp(cov5_oas[tr], y_tr, n_components=4)
            f5_tr, f5_te = csp_features(cov5_oas[tr], W5), csp_features(cov5_oas[te], W5)
            lda5 = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(f5_tr, y_tr)
            p_5_csp.extend(lda5.predict_proba(f5_te)[:, 1])

            # 3. 5ch OAS + Riemannian Tangent Space + LogReg
            ts5 = TangentSpace(metric="riemann")
            z5_tr = ts5.fit_transform(cov5_oas[tr])
            z5_te = ts5.transform(cov5_oas[te])
            clf5 = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.5, max_iter=500))])
            clf5.fit(z5_tr, y_tr)
            p_5_ts.extend(clf5.predict_proba(z5_te)[:, 1])

            # 4. 7ch OAS + Riemannian Tangent Space + LogReg
            ts7 = TangentSpace(metric="riemann")
            z7_tr = ts7.fit_transform(cov7_oas[tr])
            z7_te = ts7.transform(cov7_oas[te])
            clf7 = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.5, max_iter=500))])
            clf7.fit(z7_tr, y_tr)
            p_7_ts.extend(clf7.predict_proba(z7_te)[:, 1])

            # 5. 7ch Filter-Bank OAS + Unsupervised EA (Session/Run centering) + TS + LogReg
            c7_mu_tr, _ = apply_ea(cov7_mu[tr])
            c7_mu_te, _ = apply_ea(cov7_mu[te])  # unsupervised target centering (0 label leakage)
            c7_be_tr, _ = apply_ea(cov7_be[tr])
            c7_be_te, _ = apply_ea(cov7_be[te])
            ts_mu = TangentSpace(metric="riemann")
            ts_be = TangentSpace(metric="riemann")
            fb_tr = np.hstack([ts_mu.fit_transform(c7_mu_tr), ts_be.fit_transform(c7_be_tr)])
            fb_te = np.hstack([ts_mu.transform(c7_mu_te), ts_be.transform(c7_be_te)])
            clf_fb = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.3, max_iter=500))])
            clf_fb.fit(fb_tr, y_tr)
            p_7_fb_ea.extend(clf_fb.predict_proba(fb_te)[:, 1])

        y_true = np.asarray(y_true)
        res = {}
        for name, preds in [
            ("16ch_CSP", p_16_csp),
            ("5ch_RegCSP", p_5_csp),
            ("5ch_TS", p_5_ts),
            ("7ch_TS", p_7_ts),
            ("7ch_FB_EA", p_7_fb_ea),
        ]:
            p_arr = np.asarray(preds)
            ba = balanced_accuracy_score(y_true, (p_arr >= 0.5).astype(int)) * 100.0
            auc = roc_auc_score(y_true, p_arr)
            res[name] = (ba, auc)
        return res

    # LORO splits (Leave-One-Run-Out across Run 4, 8, 12)
    loro_splits = [(np.where(runs != r)[0], np.where(runs == r)[0]) for r in np.unique(runs)]
    loro_res = run_splits(loro_splits)

    # 5-Fold Stratified CV
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    cv_splits = list(skf.split(X_wb, y))
    cv_res = run_splits(cv_splits)

    return loro_res, cv_res


def main():
    t0 = time.time()
    print(f"Starting External Validation on PhysioNet EEGBCI ({N_SUBJECTS} Subjects: S001~S{N_SUBJECTS:03d})...")
    rows = []
    for sid in range(1, N_SUBJECTS + 1):
        try:
            X, y, runs, fs = load_subject_data(sid)
            k16, ill16, k5, ill5, k5_oas, ill5_oas, k7_oas, ill7_oas = eval_condition_numbers(X, fs)
            loro_res, cv_res = eval_models_loro_and_cv(X, y, runs, fs)
            row = {
                "subject": f"S{sid:03d}",
                "n_trials": len(y),
                "kappa_16ch_raw": k16,
                "ill16_pct": ill16,
                "kappa_5ch_raw": k5,
                "kappa_5ch_oas": k5_oas,
                "kappa_7ch_oas": k7_oas,
                "loro_16ch_ba": loro_res["16ch_CSP"][0],
                "loro_16ch_auc": loro_res["16ch_CSP"][1],
                "loro_5ch_csp_ba": loro_res["5ch_RegCSP"][0],
                "loro_5ch_ts_ba": loro_res["5ch_TS"][0],
                "loro_7ch_ts_ba": loro_res["7ch_TS"][0],
                "loro_7ch_fb_ea_ba": loro_res["7ch_FB_EA"][0],
                "loro_7ch_fb_ea_auc": loro_res["7ch_FB_EA"][1],
                "cv5_16ch_ba": cv_res["16ch_CSP"][0],
                "cv5_16ch_auc": cv_res["16ch_CSP"][1],
                "cv5_5ch_ts_ba": cv_res["5ch_TS"][0],
                "cv5_7ch_ts_ba": cv_res["7ch_TS"][0],
                "cv5_7ch_fb_ea_ba": cv_res["7ch_FB_EA"][0],
                "cv5_7ch_fb_ea_auc": cv_res["7ch_FB_EA"][1],
            }
            # Best low-ch LORO per subject (5ch or 7ch)
            row["loro_best_lowch_ba"] = max(
                row["loro_5ch_csp_ba"], row["loro_5ch_ts_ba"], row["loro_7ch_ts_ba"], row["loro_7ch_fb_ea_ba"]
            )
            rows.append(row)
            print(
                f"[{row['subject']}] kappa: 16ch={k16:,.1f} -> 5ch_OAS={k5_oas:.1f} | "
                f"LORO BA: 16ch={row['loro_16ch_ba']:.1f}% -> 7ch_FB_EA={row['loro_7ch_fb_ea_ba']:.1f}% "
                f"(5ch_TS={row['loro_5ch_ts_ba']:.1f}%)"
            )
        except Exception as e:
            print(f"[S{sid:03d}] ERROR: {e}")

    df = pd.DataFrame(rows)
    out_csv = OUT_DIR / "physionet_20subj_validation.csv"
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")

    print("\n" + "=" * 75)
    print(f"SUMMARY OVER {len(df)} EXTERNAL SUBJECTS (PhysioNet EEGBCI, Elapsed {time.time()-t0:.1f}s)")
    print("=" * 75)
    print(f"Median 0.5s Condition Number (kappa):")
    print(f"  16ch Sample Cov : {df['kappa_16ch_raw'].median():,.1f} (Ill-conditioned >10^4: {df['ill16_pct'].mean():.1f}%)")
    print(f"  5ch  Sample Cov : {df['kappa_5ch_raw'].median():,.1f}")
    print(f"  5ch  OAS Cov    : {df['kappa_5ch_oas'].median():,.1f}")
    print(f"  7ch  OAS Cov    : {df['kappa_7ch_oas'].median():,.1f}")
    print("-" * 75)
    print(f"LORO Cross-Run Balanced Accuracy (Mean ± SD across {len(df)} subjects):")
    for col, label in [
        ("loro_16ch_ba", "16ch Baseline (CSP+LDA)"),
        ("loro_5ch_csp_ba", "5ch Reg-CSP + LDA"),
        ("loro_5ch_ts_ba", "5ch OAS + Riemann TS"),
        ("loro_7ch_ts_ba", "7ch OAS + Riemann TS"),
        ("loro_7ch_fb_ea_ba", "7ch FB-OAS + EA + TS"),
    ]:
        print(f"  {label:28s}: {df[col].mean():.2f}% ± {df[col].std():.2f}%")

    t_stat, p_val = ttest_rel(df["loro_7ch_fb_ea_ba"], df["loro_16ch_ba"])
    wins = int((df["loro_7ch_fb_ea_ba"] >= df["loro_16ch_ba"]).sum())
    print("-" * 75)
    print(f"7ch_FB_EA vs 16ch_Baseline: Δ = +{df['loro_7ch_fb_ea_ba'].mean() - df['loro_16ch_ba'].mean():.2f}%p "
          f"| Win/Tie: {wins}/{len(df)} | Paired t={t_stat:.3f}, p={p_val:.4e}")
    print(f"5ch_TS vs 16ch_Baseline   : Δ = +{df['loro_5ch_ts_ba'].mean() - df['loro_16ch_ba'].mean():.2f}%p")
    print(f"Saved detailed CSV to: {out_csv}")


if __name__ == "__main__":
    main()
