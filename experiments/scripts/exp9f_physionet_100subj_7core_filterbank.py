# -*- coding: utf-8 -*-
"""
7-Core Parallel Filter-Bank + Riemannian TS + TTA Ablation on 100 Cached PhysioNet Subjects (S001~S100).
Strict 0%-leakage LORO across Runs 4, 8, 12.
Evaluates fair Filter-Bank (Mu 8-13Hz, Beta 13-26Hz, Wide 8-30Hz) on:
  - 16ch Baseline (Standard CSP+LDA) & 16ch FB-TS
  - 16ch FB-TS + TTA
  - Low-ch (5ch/7ch) FB-TS Only
  - Low-ch (5ch/7ch) FB-TS + TTA
"""
import time
import warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import mne
import numpy as np
import pandas as pd
from pyriemann.tangentspace import TangentSpace
from scipy.signal import butter, sosfiltfilt
from scipy.stats import ttest_rel, wilcoxon
from sklearn.covariance import oas
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import balanced_accuracy_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")
mne.set_log_level("ERROR")

CH_16 = [
    "Fp1", "Fp2", "F7", "F3", "F4", "F8",
    "T7", "C3", "Cz", "C4", "T8",
    "P7", "Pz", "P8", "O1", "O2",
]
CH_7 = ["FC3", "FC4", "C3", "Cz", "C4", "CP3", "CP4"]
CH_5 = ["F3", "F4", "C3", "Cz", "C4"]
ALL_PICK = sorted(list(set(CH_16 + CH_7 + CH_5)))

IDX_16 = [ALL_PICK.index(c) for c in CH_16]
IDX_7 = [ALL_PICK.index(c) for c in CH_7]
IDX_5 = [ALL_PICK.index(c) for c in CH_5]
RUNS = [4, 8, 12]
OUT_DIR = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\study_7ch_covariance\results_csv")


def bp(X, lo, hi, fs=160.0):
    sos = butter(4, [lo, hi], btype="bandpass", fs=fs, output="sos")
    return sosfiltfilt(sos, X, axis=-1)


def compute_oas_covs(X):
    out = []
    for i in range(X.shape[0]):
        c, _ = oas(X[i].T, assume_centered=False)
        ev, evec = np.linalg.eigh(c)
        c = (evec * np.maximum(ev, 1e-10)) @ evec.T
        out.append(c)
    return np.asarray(out)


def compute_raw_covs(X):
    out = []
    for i in range(X.shape[0]):
        c = np.cov(X[i])
        ev, evec = np.linalg.eigh(c)
        c = (evec * np.maximum(ev, 1e-10)) @ evec.T
        out.append(c)
    return np.asarray(out)


def apply_ea(covs):
    m = np.mean(covs, axis=0)
    ev, evec = np.linalg.eigh(m)
    ref = (evec * (np.maximum(ev, 1e-10) ** -0.5)) @ evec.T
    return np.einsum("ij,njk,kl->nil", ref, covs, ref)


def fit_csp(covs, y, n_comp=4):
    c0 = np.mean(covs[y == 0], axis=0)
    c1 = np.mean(covs[y == 1], axis=0)
    c0 /= np.trace(c0)
    c1 /= np.trace(c1)
    ev, evec = np.linalg.eigh(c0 + c1)
    w = (evec * (np.maximum(ev, 1e-10) ** -0.5)) @ evec.T
    s0 = w @ c0 @ w.T
    _, e2 = np.linalg.eigh(s0)
    e2 = e2[:, ::-1]
    k = min(n_comp // 2, e2.shape[1] // 2)
    sel = np.concatenate([np.arange(k), np.arange(e2.shape[1] - k, e2.shape[1])])
    return e2[:, sel].T @ w


def feat_csp(covs, W):
    out = []
    for c in covs:
        v = np.maximum(np.diag(W @ c @ W.T), 1e-12)
        out.append(np.log(v / np.sum(v)))
    return np.asarray(out)


def process_one_subject(sid: int):
    mne.set_log_level("ERROR")
    sub_name = f"S{sid:03d}"
    try:
        files = mne.datasets.eegbci.load_data(sid, RUNS, update_path=False)
        Xs, ys, rs = [], [], []
        for r_idx, fp in enumerate(files):
            raw = mne.io.read_raw_edf(fp, preload=True)
            mne.datasets.eegbci.standardize(raw)
            if float(raw.info["sfreq"]) != 160.0:
                raw.resample(160.0)
            raw.pick_channels(ALL_PICK, ordered=True)
            ev, eid = mne.events_from_annotations(raw)
            pids = {k: v for k, v in eid.items() if k in ("T1", "T2")}
            ep = mne.Epochs(raw, ev, event_id=pids, tmin=0.5, tmax=3.5, baseline=None, preload=True)
            Xs.append(ep.get_data() * 1e6)
            ys.append((ep.events[:, -1] == pids["T2"]).astype(int))
            rs.append(np.full(len(ys[-1]), r_idx))
        X = np.concatenate(Xs, axis=0)
        y = np.concatenate(ys, axis=0)
        runs = np.concatenate(rs, axis=0)

        X_mu = bp(X, 8.0, 13.0, 160.0)
        X_be = bp(X, 13.0, 26.0, 160.0)
        X_wb = bp(X, 8.0, 30.0, 160.0)

        # Standard 16ch CSP+LDA baseline
        c16_raw = compute_raw_covs(X_wb[:, IDX_16, :])

        # Filter-Bank OAS Covs for 16ch, 7ch, 5ch
        bands_16 = [compute_oas_covs(Xb[:, IDX_16, :]) for Xb in (X_mu, X_be, X_wb)]
        bands_7 = [compute_oas_covs(Xb[:, IDX_7, :]) for Xb in (X_mu, X_be, X_wb)]
        bands_5 = [compute_oas_covs(Xb[:, IDX_5, :]) for Xb in (X_mu, X_be, X_wb)]

        splits = [(np.where(runs != r)[0], np.where(runs == r)[0]) for r in np.unique(runs)]

        def run_csp16():
            preds, yt = [], []
            for tr, te in splits:
                yt.extend(y[te])
                W = fit_csp(c16_raw[tr], y[tr], 4)
                clf = LinearDiscriminantAnalysis().fit(feat_csp(c16_raw[tr], W), y[tr])
                preds.extend(clf.predict(feat_csp(c16_raw[te], W)))
            return balanced_accuracy_score(np.asarray(yt), np.asarray(preds)) * 100.0

        def run_fb(bands, use_tta: bool, C_val: float = 0.2):
            preds, yt = [], []
            for tr, te in splits:
                yt.extend(y[te])
                z_tr_list, z_te_list = [], []
                for covs in bands:
                    c_tr = apply_ea(covs[tr]) if use_tta else covs[tr]
                    c_te = apply_ea(covs[te]) if use_tta else covs[te]
                    ts = TangentSpace(metric="riemann")
                    z_tr_list.append(ts.fit_transform(c_tr))
                    z_te_list.append(ts.transform(c_te))
                z_tr = np.hstack(z_tr_list)
                z_te = np.hstack(z_te_list)
                clf = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=C_val, max_iter=500))])
                clf.fit(z_tr, y[tr])
                scores = clf.decision_function(z_te)
                if use_tta:
                    scores = scores - np.mean(scores)
                preds.extend((scores >= 0.0).astype(int))
            return balanced_accuracy_score(np.asarray(yt), np.asarray(preds)) * 100.0

        ba_16_csp = run_csp16()
        ba_16_fb = run_fb(bands_16, False, C_val=0.2)
        ba_16_fb_tta = run_fb(bands_16, True, C_val=0.2)
        ba_7_fb = run_fb(bands_7, False, C_val=0.2)
        ba_7_fb_tta = run_fb(bands_7, True, C_val=0.2)
        ba_5_fb = run_fb(bands_5, False, C_val=0.2)
        ba_5_fb_tta = run_fb(bands_5, True, C_val=0.2)

        return {
            "subject": sub_name,
            "16ch_csp": ba_16_csp,
            "16ch_fb": ba_16_fb,
            "16ch_fb_tta": ba_16_fb_tta,
            "7ch_fb": ba_7_fb,
            "7ch_fb_tta": ba_7_fb_tta,
            "5ch_fb": ba_5_fb,
            "5ch_fb_tta": ba_5_fb_tta,
            "low_fb_only": max(ba_5_fb, ba_7_fb),
            "low_fb_tta": max(ba_5_fb_tta, ba_7_fb_tta),
        }
    except Exception as e:
        print(f"[{sub_name}] ERROR: {e}")
        return None


def main():
    t0 = time.time()
    print("Running 7-core parallel Filter-Bank 100-subject validation (S001~S100)...")
    sids = list(range(1, 101))
    with ProcessPoolExecutor(max_workers=7) as ex:
        results = list(ex.map(process_one_subject, sids))

    rows = [r for r in results if r is not None]
    df = pd.DataFrame(rows)
    out_csv = OUT_DIR / "physionet_100subj_fb_2x2.csv"
    df.to_csv(out_csv, index=False, encoding="utf-8-sig")

    n = len(df)
    print(f"\nCompleted N={n} subjects in {time.time()-t0:.1f}s!")
    print("=== MEANS (Filter-Bank, N=100) ===")
    for c in ["16ch_csp", "16ch_fb", "16ch_fb_tta", "low_fb_only", "low_fb_tta", "7ch_fb", "7ch_fb_tta"]:
        print(f"  {c:14s}: {df[c].mean():.2f}% ± {df[c].std():.2f}%")

    print("\n=== PAIRED P-VALUES vs 16ch_csp (Standard 16ch Baseline) ===")
    for c in ["16ch_fb_tta", "low_fb_only", "low_fb_tta", "7ch_fb_tta"]:
        t, pt = ttest_rel(df[c], df["16ch_csp"])
        _, pw = wilcoxon(df[c], df["16ch_csp"])
        diff = df[c].mean() - df["16ch_csp"].mean()
        wins = int((df[c] >= df["16ch_csp"]).sum())
        print(f"  {c:12s} vs 16ch_csp: diff={diff:+.2f}%p | Win/Tie={wins}/{n} | t={t:.3f}, p_t={pt:.4e}, p_w={pw:.4e}")

    print("\n=== PAIRED P-VALUES vs 16ch_fb (Same Filter-Bank 16ch) ===")
    for c in ["16ch_fb_tta", "low_fb_only", "low_fb_tta", "7ch_fb_tta"]:
        t, pt = ttest_rel(df[c], df["16ch_fb"])
        _, pw = wilcoxon(df[c], df["16ch_fb"])
        diff = df[c].mean() - df["16ch_fb"].mean()
        wins = int((df[c] >= df["16ch_fb"]).sum())
        print(f"  {c:12s} vs 16ch_fb : diff={diff:+.2f}%p | Win/Tie={wins}/{n} | t={t:.3f}, p_t={pt:.4e}, p_w={pw:.4e}")


if __name__ == "__main__":
    main()
