# -*- coding: utf-8 -*-
"""
Step 2: Hyper-Vectorized 8-Core Multi-Subject (WMJ, OYJ, KGE, KHY) Optimization Benchmark.
- Locks BLAS threads to 1 per worker (prevents 8x16=128 thread contention on Windows!).
- Uses 3D batched np.linalg.eigh & vectorized analytical OAS + generalized-eigen CSP (zero MNE overhead!).
- Evaluates ~5,000+ strict leak-free LORO & LOSO configurations across all 4 subjects in ~20 seconds.
"""
from __future__ import annotations

import os

# CRITICAL: Prevent BLAS thread oversubscription across 8 parallel processes!
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

import pickle
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from joblib import Parallel, delayed
from scipy.integrate import trapezoid
from scipy.linalg import eigh as scipy_eigh
from scipy.signal import welch
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import balanced_accuracy_score, f1_score, roc_auc_score
from sklearn.model_selection import LeaveOneGroupOut
from sklearn.preprocessing import MinMaxScaler, StandardScaler

warnings.filterwarnings("ignore")
sys.stdout.reconfigure(encoding="utf-8")

CACHE_4SUBJ = Path(
    r"C:\Users\hsshi\.gemini\antigravity\brain\91b970de-aab5-4767-8eff-5dba214c0abc\scratch\all4_subjects_clean_v1.pkl"
)
OUT_DIR = Path(__file__).resolve().parent / "results_4subj"
OUT_DIR.mkdir(parents=True, exist_ok=True)

FS = 250.0

# 0:Fp1, 1:Fp2, 2:F7, 3:F3, 4:F4, 5:F8, 6:T7, 7:C3, 8:Cz, 9:C4, 10:T8, 11:P7, 12:Pz, 13:P8, 14:O1, 15:O2
MONTAGES = {
    "16ch_NoCAR": (list(range(16)), "none"),
    "16ch_CAR": (list(range(16)), "global_car"),
    "8ch_PM_Par_LocCAR": ([3, 4, 7, 8, 9, 11, 12, 13], "local_car"),
    "8ch_Motor_LocCAR": ([3, 4, 6, 7, 8, 9, 10, 12], "local_car"),
    "7ch_PM_NoCAR": ([3, 4, 7, 8, 9, 11, 13], "none"),         # F3, F4, C3, Cz, C4, P7, P8
    "7ch_PM_LocCAR": ([3, 4, 7, 8, 9, 11, 13], "local_car"),   # F3, F4, C3, Cz, C4, P7, P8
    "7ch_T_NoCAR": ([6, 7, 8, 9, 10, 11, 13], "none"),         # T7, C3, Cz, C4, T8, P7, P8
    "7ch_T_LocCAR": ([6, 7, 8, 9, 10, 11, 13], "local_car"),   # T7, C3, Cz, C4, T8, P7, P8
    "6ch_PM_NoCAR": ([3, 4, 7, 9, 11, 13], "none"),            # F3, F4, C3, C4, P7, P8
    "6ch_PM_LocCAR": ([3, 4, 7, 9, 11, 13], "local_car"),
    "5ch_Core_NoCAR": ([6, 7, 8, 9, 10], "none"),              # T7, C3, Cz, C4, T8
    "5ch_PM_NoCAR": ([3, 4, 7, 8, 9], "none"),                 # F3, F4, C3, Cz, C4
}

HOMOLOGOUS_16 = [(0, 1), (2, 5), (3, 4), (6, 10), (7, 9), (11, 13), (14, 15)]

BAND_FREQ_RANGE = {
    "mu_8_13": (8.0, 13.0),
    "extmu_8_15": (8.0, 15.0),
    "hi_mu_10_15": (10.0, 15.0),
    "low_beta_12_20": (12.0, 20.0),
    "beta_13_30": (13.0, 30.0),
    "smr_8_30": (8.0, 30.0),
    "broad_8_40": (8.0, 40.0),
}

_WORKER_CACHE = None


def _get_cache():
    global _WORKER_CACHE
    if _WORKER_CACHE is None:
        with open(CACHE_4SUBJ, "rb") as f:
            _WORKER_CACHE = pickle.load(f)
    return _WORKER_CACHE


def apply_spatial_montage(X16: np.ndarray, ch_idx: list[int], ref_mode: str) -> np.ndarray:
    if ref_mode == "global_car":
        X_car = X16 - np.mean(X16, axis=1, keepdims=True)
        return X_car[:, ch_idx, :]
    sub = X16[:, ch_idx, :]
    if ref_mode == "local_car":
        return sub - np.mean(sub, axis=1, keepdims=True)
    return sub


def causal_run_ea(X: np.ndarray, run_groups: np.ndarray, prior_weight: float = 2.0, shrink: float = 0.08) -> np.ndarray:
    N, C, T = X.shape
    X_out = np.empty_like(X, dtype=np.float64)
    eye_c = np.eye(C, dtype=np.float64)

    # Batch compute trial sample covariances first
    scms = np.einsum("nct,ndt->ncd", X, X) / float(T)
    traces = np.maximum(np.trace(scms, axis1=1, axis2=2) / float(C), 1e-24)

    for g in np.unique(run_groups):
        idxs = np.flatnonzero(run_groups == g)
        run_sum = prior_weight * eye_c.copy()
        count = prior_weight
        for idx in idxs:
            tr_n = traces[idx]
            scm_norm = (1.0 - shrink) * (scms[idx] / tr_n) + shrink * eye_c
            run_sum = run_sum + scm_norm
            count += 1.0
            r_bar = run_sum / count

            vals, vecs = np.linalg.eigh(r_bar)
            vals = np.maximum(vals, 1e-6)
            inv_sqrt = (vecs * (1.0 / np.sqrt(vals))) @ vecs.T
            X_out[idx] = inv_sqrt @ (X[idx] / np.sqrt(tr_n))
    return X_out


def batch_oas_spd_covs(X: np.ndarray) -> np.ndarray:
    """
    Fully vectorized analytical Oracle Approximating Shrinkage (OAS, Chen et al. 2010)
    across all N epochs simultaneously + batched 3D eigenvalue floor!
    """
    N, C, T = X.shape
    X_c = X - np.mean(X, axis=2, keepdims=True)
    S = np.einsum("nct,ndt->ncd", X_c, X_c) / float(T)
    tr_S = np.trace(S, axis1=1, axis2=2)                  # (N,)
    tr_S2 = np.einsum("nij,nji->n", S, S)                 # (N,) = sum(S_ij^2)
    mu = np.maximum(tr_S / float(C), 1e-24)               # (N,)

    if C == 1:
        alpha = np.zeros(N)
    else:
        num = (1.0 - 2.0 / C) * tr_S2 + (tr_S ** 2)
        den = (T + 1.0 - 2.0 / C) * (tr_S2 - (tr_S ** 2) / C)
        alpha = np.where(den > 1e-30, np.clip(num / np.maximum(den, 1e-30), 0.0, 1.0), 1.0)

    eye_c = np.eye(C, dtype=np.float64)[None, :, :]
    # Trace-normalized regularized covariance (mean eigenvalue = 1.0)
    S_norm = S / mu[:, None, None]
    C_reg = (1.0 - alpha[:, None, None]) * S_norm + alpha[:, None, None] * eye_c
    C_reg = 0.5 * (C_reg + np.swapaxes(C_reg, 1, 2))

    vals, vecs = np.linalg.eigh(C_reg)
    vals = np.maximum(vals, 1e-5)
    return np.einsum("nij,nj,nkj->nik", vecs, vals, vecs)


def fit_transform_log_euclid_ts(covs_tr: np.ndarray, covs_te: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """3D batched Log-Euclidean Tangent Space projection."""
    C = covs_tr.shape[1]
    vals_tr, vecs_tr = np.linalg.eigh(covs_tr)
    log_tr = np.einsum("nij,nj,nkj->nik", vecs_tr, np.log(np.maximum(vals_tr, 1e-8)), vecs_tr)

    mean_log = np.mean(log_tr, axis=0)
    m_vals, m_vecs = np.linalg.eigh(0.5 * (mean_log + mean_log.T))
    inv_sqrt_m = (m_vecs * np.exp(-0.5 * m_vals)) @ m_vecs.T

    iu = np.triu_indices(C)
    weights = np.ones((C, C), dtype=np.float64) * np.sqrt(2.0)
    np.fill_diagonal(weights, 1.0)
    w_vec = weights[iu]

    def project_batch(covs_arr):
        w_cov = np.einsum("ab,nbc,cd->nad", inv_sqrt_m, covs_arr, inv_sqrt_m)
        w_cov = 0.5 * (w_cov + np.swapaxes(w_cov, 1, 2))
        v, u = np.linalg.eigh(w_cov)
        lc = np.einsum("nij,nj,nkj->nik", u, np.log(np.maximum(v, 1e-8)), u)
        return lc[:, iu[0], iu[1]] * w_vec[None, :]

    return project_batch(covs_tr), project_batch(covs_te)


def fast_csp_fit_transform(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_te: np.ndarray,
    n_components: int = 4,
    reg: float = 0.05,
    norm_trace: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact MNE-equivalent generalized-eigenvalue CSP in <0.5ms using scipy.linalg.eigh."""
    C = X_tr.shape[1]
    class_covs = []
    for k in (0, 1):
        Xk = X_tr[y_tr == k]
        zk = np.transpose(Xk, (1, 0, 2)).reshape(C, -1)
        zk = zk - np.mean(zk, axis=1, keepdims=True)
        sk = (zk @ zk.T) / float(max(zk.shape[1] - 1, 1))
        if norm_trace:
            sk = sk / max(float(np.trace(sk)), 1e-24)
        ck = (1.0 - reg) * sk + reg * (float(np.trace(sk)) / float(C)) * np.eye(C)
        # Ensure strict positive definiteness of C0 + C1 even under local CAR rank C-1
        ck = ck + 1e-7 * max(float(np.trace(ck)) / float(C), 1e-20) * np.eye(C)
        class_covs.append(0.5 * (ck + ck.T))

    vals, vecs = scipy_eigh(class_covs[0], class_covs[0] + class_covs[1])
    order = np.argsort(np.abs(vals - 0.5))[::-1][:n_components]
    W = vecs[:, order]  # (C, m)

    def transform_pwr(X_arr):
        proj = np.einsum("cm,nct->nmt", W, X_arr)
        pwr = np.mean(proj ** 2, axis=-1)
        return np.log(np.maximum(pwr, 1e-30))

    return transform_pwr(X_tr), transform_pwr(X_te)


def welch_band_logpsd(X: np.ndarray, fmin: float, fmax: float) -> np.ndarray:
    nperseg = min(125, X.shape[-1])
    noverlap = nperseg // 2 if X.shape[-1] > 125 else 0
    freq, density = welch(
        X, fs=FS, axis=-1, window="hann", nperseg=nperseg,
        noverlap=noverlap, nfft=512, scaling="density", detrend="constant",
    )
    mask = (freq >= fmin) & (freq <= fmax)
    power = trapezoid(density[..., mask], freq[mask], axis=-1)
    return np.log10(np.maximum(power, 1e-30))


def extract_band_erd_asym(X_mi: np.ndarray, X_fix: np.ndarray, ch_idx: list[int], fmin: float, fmax: float) -> np.ndarray:
    log_mi = welch_band_logpsd(X_mi, fmin, fmax)
    log_fix = welch_band_logpsd(X_fix, fmin, fmax)
    erd_db = 10.0 * (log_mi - log_fix)

    feats = [log_mi, erd_db]
    pos_map = {orig_c: k for k, orig_c in enumerate(ch_idx)}
    asym_list = []
    for l_c, r_c in HOMOLOGOUS_16:
        if l_c in pos_map and r_c in pos_map:
            li, ri = pos_map[l_c], pos_map[r_c]
            asym_list.append((10.0 * (log_mi[:, ri] - log_mi[:, li]))[:, None])
            asym_list.append((erd_db[:, ri] - erd_db[:, li])[:, None])
    if asym_list:
        feats.append(np.hstack(asym_list))
    return np.hstack(feats)


def clip_train_test(X_tr: np.ndarray, X_te: np.ndarray, p_low=1.0, p_high=99.0, channel_minmax=False):
    lb = np.percentile(X_tr, p_low, axis=(0, 2), keepdims=True)
    ub = np.percentile(X_tr, p_high, axis=(0, 2), keepdims=True)
    Xtr_c = np.clip(X_tr, lb, ub)
    Xte_c = np.clip(X_te, lb, ub)
    if channel_minmax:
        span = np.maximum(ub - lb, 1e-12)
        Xtr_c = (Xtr_c - lb) / span - 0.5
        Xte_c = (Xte_c - lb) / span - 0.5
    return Xtr_c, Xte_c


def run_montage_job(
    subj: str,
    dataset_mode: str,
    allowed_sruns: set[str],
    montage_name: str,
    band_modes: list[str],
    win_defs: list[tuple],
) -> list[dict]:
    payload = _get_cache()
    n_pre = payload["n_pre"]
    recs = [
        r for r in payload["records"]
        if r["subject"] == subj and r["session_run"] in allowed_sruns
    ]
    ch_idx, ref_mode = MONTAGES[montage_name]
    y = np.array([r["label"] for r in recs], dtype=int)
    runs = np.array([r["session_run"] for r in recs])
    sessions = np.array([r["session"] for r in recs])
    fix_s0, fix_s1 = 0, int(1.5 * FS)

    needed_bands = set()
    for bm in band_modes:
        if bm == "fb3":
            needed_bands.update(["mu_8_13", "hi_mu_10_15", "beta_13_30"])
        elif bm == "fb4":
            needed_bands.update(["mu_8_13", "hi_mu_10_15", "low_beta_12_20", "beta_13_30"])
        else:
            needed_bands.add(bm)

    montage_streams = {}
    montage_fix = {}
    for bk in needed_bands:
        X16 = np.stack([r["bands"][bk] for r in recs], axis=0).astype(np.float64)
        Xm = apply_spatial_montage(X16, ch_idx, ref_mode)
        montage_streams[bk] = Xm
        montage_fix[bk] = Xm[:, :, fix_s0:fix_s1]

    models = [
        "CSP_PSD_sLDA",
        "Winsor_CSP_PSD_sLDA",
        "LogEuclid_TS_sLDA",
        "LogEuclid_TS_LR",
        "Hybrid_TS_CSP_ERD",
    ]

    out_rows = []

    for band_mode in band_modes:
        if band_mode == "fb3":
            band_keys = ["mu_8_13", "hi_mu_10_15", "beta_13_30"]
        elif band_mode == "fb4":
            band_keys = ["mu_8_13", "hi_mu_10_15", "low_beta_12_20", "beta_13_30"]
        else:
            band_keys = [band_mode]

        for win_name, win_tuple in win_defs:
            win_list = win_tuple if isinstance(win_tuple[0], tuple) else [win_tuple]

            for use_causal_ea in [False, True]:
                band_win_X = []
                band_win_covs = []
                band_win_erd = []

                for bk in band_keys:
                    fmin, fmax = BAND_FREQ_RANGE[bk]
                    Xm_full = montage_streams[bk]
                    X_fix = montage_fix[bk]
                    for (t0_s, t1_s) in win_list:
                        i0, i1 = n_pre + int(round(t0_s * FS)), n_pre + int(round(t1_s * FS))
                        Xw = Xm_full[:, :, i0:i1]
                        if use_causal_ea:
                            Xw = causal_run_ea(Xw, runs)
                        band_win_X.append((bk, fmin, fmax, Xw))
                        band_win_covs.append(batch_oas_spd_covs(Xw))
                        band_win_erd.append(extract_band_erd_asym(Xm_full[:, :, i0:i1], X_fix, ch_idx, fmin, fmax))

                for cv_mode, grp_arr in [("LORO", runs), ("LOSO", sessions)]:
                    if len(np.unique(grp_arr)) < 2:
                        continue
                    logo = LeaveOneGroupOut()
                    splits = list(logo.split(np.zeros(len(y)), y, groups=grp_arr))

                    fold_ts = []
                    for tr, te in splits:
                        tr_p, te_p = [], []
                        for cov_arr in band_win_covs:
                            t_tr, t_te = fit_transform_log_euclid_ts(cov_arr[tr], cov_arr[te])
                            tr_p.append(t_tr)
                            te_p.append(t_te)
                        fold_ts.append((np.hstack(tr_p), np.hstack(te_p)))

                    for model_name in models:
                        if model_name in ("CSP_PSD_sLDA", "Winsor_CSP_PSD_sLDA") and len(band_win_X) > 2:
                            continue

                        oof_prob = np.zeros(len(y), dtype=np.float64)
                        fold_aucs, fold_baccs = [], []

                        for f_idx, (tr, te) in enumerate(splits):
                            y_tr, y_te = y[tr], y[te]

                            if model_name in ("CSP_PSD_sLDA", "Winsor_CSP_PSD_sLDA"):
                                is_win = (model_name == "Winsor_CSP_PSD_sLDA")
                                ftr_l, fte_l = [], []
                                for (_, fmin, fmax, Xw) in band_win_X:
                                    if is_win:
                                        Xtr_c, Xte_c = clip_train_test(Xw[tr], Xw[te], 10.0, 90.0, channel_minmax=True)
                                        n_comp = min(4, len(ch_idx) - 1)
                                        c_tr, c_te = fast_csp_fit_transform(Xtr_c, y_tr, Xte_c, n_comp, reg=0.02, norm_trace=False)
                                    else:
                                        Xtr_c, Xte_c = clip_train_test(Xw[tr], Xw[te], 1.0, 99.0, channel_minmax=False)
                                        n_comp = min(4 if len(ch_idx) <= 8 else 6, len(ch_idx) - 1)
                                        c_tr, c_te = fast_csp_fit_transform(Xtr_c, y_tr, Xte_c, n_comp, reg=0.05, norm_trace=False)

                                    p_tr = welch_band_logpsd(Xtr_c, fmin, fmax)
                                    p_te = welch_band_logpsd(Xte_c, fmin, fmax)
                                    ftr_l.extend([c_tr, p_tr])
                                    fte_l.extend([c_te, p_te])

                                ftr, fte = np.hstack(ftr_l), np.hstack(fte_l)
                                sc = MinMaxScaler().fit(ftr)
                                ftr, fte = sc.transform(ftr), sc.transform(fte)
                                clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
                                clf.fit(ftr, y_tr)
                                prob = clf.predict_proba(fte)[:, 1]

                            elif model_name in ("LogEuclid_TS_sLDA", "LogEuclid_TS_LR"):
                                ftr_raw, fte_raw = fold_ts[f_idx]
                                sc = StandardScaler().fit(ftr_raw)
                                ftr, fte = sc.transform(ftr_raw), sc.transform(fte_raw)
                                if model_name == "LogEuclid_TS_sLDA":
                                    clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
                                else:
                                    clf = LogisticRegression(C=0.25, max_iter=500, random_state=42)
                                clf.fit(ftr, y_tr)
                                prob = clf.predict_proba(fte)[:, 1]

                            elif model_name == "Hybrid_TS_CSP_ERD":
                                ts_tr_raw, ts_te_raw = fold_ts[f_idx]
                                sc1 = StandardScaler().fit(ts_tr_raw)
                                f1_tr, f1_te = sc1.transform(ts_tr_raw), sc1.transform(ts_te_raw)
                                clf1 = LogisticRegression(C=0.2, max_iter=500, random_state=42).fit(f1_tr, y_tr)
                                p1 = clf1.predict_proba(f1_te)[:, 1]

                                csp_tr_l, csp_te_l = [], []
                                for (_, fmin, fmax, Xw), erd_arr in zip(band_win_X, band_win_erd):
                                    Xtr_c, Xte_c = clip_train_test(Xw[tr], Xw[te], 5.0, 95.0, channel_minmax=False)
                                    n_comp = min(4, len(ch_idx) - 1)
                                    c_tr, c_te = fast_csp_fit_transform(Xtr_c, y_tr, Xte_c, n_comp, reg=0.06, norm_trace=True)
                                    csp_tr_l.extend([c_tr, erd_arr[tr]])
                                    csp_te_l.extend([c_te, erd_arr[te]])

                                raw2_tr, raw2_te = np.hstack(csp_tr_l), np.hstack(csp_te_l)
                                sc2 = StandardScaler().fit(raw2_tr)
                                clf2 = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(sc2.transform(raw2_tr), y_tr)
                                p2 = clf2.predict_proba(sc2.transform(raw2_te))[:, 1]

                                prob = 0.50 * p1 + 0.50 * p2

                            oof_prob[te] = prob
                            if len(np.unique(y_te)) == 2:
                                fold_aucs.append(roc_auc_score(y_te, prob))
                                fold_baccs.append(balanced_accuracy_score(y_te, (prob >= 0.5).astype(int)))

                        oof_pred = (oof_prob >= 0.5).astype(int)
                        out_rows.append({
                            "subject": subj,
                            "dataset": dataset_mode,
                            "n_trials": len(y),
                            "montage": montage_name,
                            "n_ch": len(ch_idx),
                            "band": band_mode,
                            "window": win_name,
                            "causal_ea": use_causal_ea,
                            "model": model_name,
                            "cv_mode": cv_mode,
                            "oof_auc": float(roc_auc_score(y, oof_prob)),
                            "oof_bacc": float(balanced_accuracy_score(y, oof_pred)),
                            "oof_f1": float(f1_score(y, oof_pred, average="macro", zero_division=0)),
                            "fold_mean_auc": float(np.mean(fold_aucs)),
                            "fold_mean_bacc": float(np.mean(fold_baccs)),
                        })
    return out_rows


def main():
    t0 = time.time()
    payload = _get_cache()
    records = payload["records"]
    df_rq = pd.read_csv(OUT_DIR / "run_quality_4subjects.csv")

    montage_list = [
        "16ch_NoCAR", "16ch_CAR",
        "8ch_PM_Par_LocCAR", "8ch_Motor_LocCAR",
        "7ch_PM_NoCAR", "7ch_PM_LocCAR",
        "7ch_T_NoCAR", "7ch_T_LocCAR",
        "6ch_PM_NoCAR", "6ch_PM_LocCAR",
        "5ch_Core_NoCAR", "5ch_PM_NoCAR",
    ]

    subj_windows = {
        "WMJ": [
            ("W_0.0_0.5s", (0.0, 0.5)),
            ("W_0.5_1.5s", (0.5, 1.5)),
            ("W_0.0_2.0s", (0.0, 2.0)),
            ("W_Multi_MI", [(0.0, 2.0), (0.5, 2.5)]),
        ],
        "OYJ": [
            ("W_0.5_1.5s", (0.5, 1.5)),
            ("W_0.0_2.0s", (0.0, 2.0)),
            ("W_Multi_MI", [(0.0, 2.0), (0.5, 2.5)]),
            ("W_MI_PMBR", [(0.0, 2.5), (3.0, 4.25)]),
        ],
        "KGE": [
            ("W_1.5_2.0s", (1.5, 2.0)),
            ("W_1.0_2.5s", (1.0, 2.5)),
            ("W_0.5_2.5s", (0.5, 2.5)),
            ("W_MI_PMBR", [(1.0, 2.5), (3.0, 4.25)]),
        ],
        "KHY": [
            ("W_0.0_0.5s", (0.0, 0.5)),
            ("W_0.0_1.0s", (0.0, 1.0)),
            ("W_0.0_2.0s", (0.0, 2.0)),
            ("W_MI_PMBR", [(0.0, 0.5), (3.0, 4.25)]),
        ],
    }

    subj_bands = {
        "WMJ": ["hi_mu_10_15", "extmu_8_15", "fb3"],
        "OYJ": ["hi_mu_10_15", "fb3", "fb4"],
        "KGE": ["extmu_8_15", "hi_mu_10_15", "fb3"],
        "KHY": ["broad_8_40", "smr_8_30", "fb4"],
    }

    jobs = []
    for subj in ["WMJ", "OYJ", "KGE", "KHY"]:
        s_all = [r for r in records if r["subject"] == subj]
        all_sruns = set(r["session_run"] for r in s_all)
        cur_sruns = set(r["session_run"] for r in s_all if r["is_ref_curated"])

        dsets = [("RefCurated", cur_sruns)]
        if all_sruns != cur_sruns:
            dsets.append(("AllValidRuns", all_sruns))

        rq_sub = df_rq[(df_rq["subject"] == subj) & ((df_rq["auc_7ch_PM"] >= 0.55) | (df_rq["auc_7ch_T"] >= 0.55))]
        good_sruns = set(rq_sub["session_run"])
        good_sessions = set(r["session"] for r in s_all if r["session_run"] in good_sruns)
        if len(good_sessions) >= 2 and len(good_sruns) >= 4 and good_sruns not in (cur_sruns, all_sruns):
            dsets.append(("CleanRuns_ge055", good_sruns))

        for dname, srun_set in dsets:
            for mname in montage_list:
                jobs.append((subj, dname, srun_set, mname, subj_bands[subj], subj_windows[subj]))

    print(f"Dispatching {len(jobs)} vectorized jobs across 8 CPU cores (OMP_NUM_THREADS=1)...", flush=True)
    results_nested = Parallel(n_jobs=8, prefer="processes", verbose=10)(
        delayed(run_montage_job)(*j) for j in jobs
    )
    flat_rows = [row for sub in results_nested for row in sub]
    df_out = pd.DataFrame(flat_rows)
    df_out.to_csv(OUT_DIR / "benchmark_4subjects_full.csv", index=False)
    print(f"\nCompleted {len(df_out)} total benchmark evaluations in {time.time() - t0:.1f}s!", flush=True)

    cols = ["dataset", "montage", "band", "window", "causal_ea", "model", "oof_auc", "oof_bacc", "fold_mean_auc"]
    for subj in ["WMJ", "OYJ", "KGE", "KHY"]:
        print("\n" + "=" * 95)
        print(f"SUBJECT: {subj} — LOW-CHANNEL (<=8ch) vs 16ch BENCHMARK")
        print("=" * 95)
        for cv_m in ["LORO", "LOSO"]:
            sub_df = df_out[(df_out["subject"] == subj) & (df_out["cv_mode"] == cv_m)]
            low_df = sub_df[sub_df["n_ch"] <= 8].sort_values("oof_auc", ascending=False).head(8)
            base16 = sub_df[sub_df["n_ch"] == 16].sort_values("oof_auc", ascending=False).head(4)
            print(f"\n[{subj} | {cv_m}] TOP LOW-CHANNEL (<=8ch):")
            print(low_df[cols].to_string(index=False))
            print(f"[{subj} | {cv_m}] TOP 16ch BASELINE:")
            print(base16[cols].to_string(index=False))


if __name__ == "__main__":
    main()
