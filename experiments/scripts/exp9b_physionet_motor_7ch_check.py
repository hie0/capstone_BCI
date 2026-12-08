# -*- coding: utf-8 -*-
"""
Fast comparison on cached PhysioNet EEGBCI (20 subjects, S001~S020):
Strict 0%-leakage LORO across Runs 4, 8, 12.
Tests 16ch Baseline vs 5ch_PM (F3,F4,C3,Cz,C4) vs 7ch_MotorStrip (FC3,FC4,C3,Cz,C4,CP3,CP4)
with multi-band OAS + Reg-CSP/Riemann TS + sLDA/LogReg.
"""
import warnings
from pathlib import Path
import mne
import numpy as np
import pandas as pd
from pyriemann.tangentspace import TangentSpace
from scipy.signal import butter, sosfiltfilt
from scipy.stats import ttest_rel
from sklearn.covariance import oas
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import balanced_accuracy_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")
mne.set_log_level("ERROR")

CH_16 = [
    "Fp1", "Fp2", "F7", "F3", "F4", "F8",
    "T7", "C3", "Cz", "C4", "T8",
    "P7", "Pz", "P8", "O1", "O2",
]
CH_5_PM = ["F3", "F4", "C3", "Cz", "C4"]
CH_7_STRIP = ["FC3", "FC4", "C3", "Cz", "C4", "CP3", "CP4"]
ALL_PICK = sorted(list(set(CH_16 + CH_7_STRIP)))

IDX_16 = [ALL_PICK.index(c) for c in CH_16]
IDX_5 = [ALL_PICK.index(c) for c in CH_5_PM]
IDX_7S = [ALL_PICK.index(c) for c in CH_7_STRIP]

RUNS = [4, 8, 12]


def bp(X, lo, hi, fs):
    sos = butter(4, [lo, hi], btype="bandpass", fs=fs, output="sos")
    return sosfiltfilt(sos, X, axis=-1)


def covs_oas(X):
    out = []
    for i in range(X.shape[0]):
        c, _ = oas(X[i].T, assume_centered=False)
        ev, evec = np.linalg.eigh(c)
        c = (evec * np.maximum(ev, 1e-10)) @ evec.T
        out.append(c)
    return np.asarray(out)


def covs_raw(X):
    out = []
    for i in range(X.shape[0]):
        c = np.cov(X[i])
        ev, evec = np.linalg.eigh(c)
        c = (evec * np.maximum(ev, 1e-10)) @ evec.T
        out.append(c)
    return np.asarray(out)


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


rows = []
for sid in range(1, 21):
    files = mne.datasets.eegbci.load_data(sid, RUNS, update_path=False)
    Xs, ys, rs = [], [], []
    fs = 160.0
    for r_idx, fp in enumerate(files):
        raw = mne.io.read_raw_edf(fp, preload=True)
        mne.datasets.eegbci.standardize(raw)
        raw.pick_channels(ALL_PICK, ordered=True)
        fs = float(raw.info["sfreq"])
        ev, eid = mne.events_from_annotations(raw)
        pids = {k: v for k, v in eid.items() if k in ("T1", "T2")}
        ep = mne.Epochs(raw, ev, event_id=pids, tmin=0.5, tmax=3.5, baseline=None, preload=True)
        Xs.append(ep.get_data() * 1e6)
        ys.append((ep.events[:, -1] == pids["T2"]).astype(int))
        rs.append(np.full(len(ys[-1]), r_idx))
    X = np.concatenate(Xs, axis=0)
    y = np.concatenate(ys, axis=0)
    runs = np.concatenate(rs, axis=0)

    # Bands: 8-30, 8-14, 14-26
    X_wb = bp(X, 8.0, 30.0, fs)
    X_mu = bp(X, 8.0, 14.0, fs)
    X_be = bp(X, 14.0, 26.0, fs)

    c16 = covs_raw(X_wb[:, IDX_16, :])
    c5 = covs_oas(X_wb[:, IDX_5, :])
    c7s_wb = covs_oas(X_wb[:, IDX_7S, :])
    c7s_mu = covs_oas(X_mu[:, IDX_7S, :])
    c7s_be = covs_oas(X_be[:, IDX_7S, :])

    splits = [(np.where(runs != r)[0], np.where(runs == r)[0]) for r in np.unique(runs)]
    p16, p5, p7s_ts, p7s_fb, yt = [], [], [], [], []

    for tr, te in splits:
        y_tr, y_te = y[tr], y[te]
        yt.extend(y_te)

        # 16ch CSP+LDA
        W16 = fit_csp(c16[tr], y_tr, 4)
        p16.extend(LinearDiscriminantAnalysis().fit(feat_csp(c16[tr], W16), y_tr).predict_proba(feat_csp(c16[te], W16))[:, 1])

        # 5ch RegCSP + sLDA
        W5 = fit_csp(c5[tr], y_tr, 4)
        p5.extend(LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(feat_csp(c5[tr], W5), y_tr).predict_proba(feat_csp(c5[te], W5))[:, 1])

        # 7ch_MotorStrip OAS + TS + LogReg
        ts7 = TangentSpace(metric="riemann")
        clf7 = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.5, max_iter=500))])
        clf7.fit(ts7.fit_transform(c7s_wb[tr]), y_tr)
        p7s_ts.extend(clf7.predict_proba(ts7.transform(c7s_wb[te]))[:, 1])

        # 7ch_MotorStrip Filter-Bank (Mu+Beta+WB) OAS + TS + LogReg (no noisy 15-trial EA)
        ts_m, ts_b, ts_w = TangentSpace("riemann"), TangentSpace("riemann"), TangentSpace("riemann")
        fb_tr = np.hstack([ts_m.fit_transform(c7s_mu[tr]), ts_b.fit_transform(c7s_be[tr]), ts_w.fit_transform(c7s_wb[tr])])
        fb_te = np.hstack([ts_m.transform(c7s_mu[te]), ts_b.transform(c7s_be[te]), ts_w.transform(c7s_wb[te])])
        clf_fb = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.1, max_iter=500))])
        clf_fb.fit(fb_tr, y_tr)
        p7s_fb.extend(clf_fb.predict_proba(fb_te)[:, 1])

    yt = np.asarray(yt)
    ba16 = balanced_accuracy_score(yt, (np.asarray(p16) >= 0.5).astype(int)) * 100
    ba5 = balanced_accuracy_score(yt, (np.asarray(p5) >= 0.5).astype(int)) * 100
    ba7ts = balanced_accuracy_score(yt, (np.asarray(p7s_ts) >= 0.5).astype(int)) * 100
    ba7fb = balanced_accuracy_score(yt, (np.asarray(p7s_fb) >= 0.5).astype(int)) * 100
    auc16 = roc_auc_score(yt, np.asarray(p16))
    auc7fb = roc_auc_score(yt, np.asarray(p7s_fb))
    rows.append({
        "subject": f"S{sid:03d}", "ba_16ch": ba16, "auc_16ch": auc16,
        "ba_5ch_csp": ba5, "ba_7ch_strip_ts": ba7ts, "ba_7ch_strip_fb": ba7fb, "auc_7ch_strip_fb": auc7fb
    })
    print(f"[S{sid:03d}] 16ch={ba16:.1f}% | 5ch={ba5:.1f}% | 7ch_Strip_TS={ba7ts:.1f}% | 7ch_Strip_FB={ba7fb:.1f}%")

df = pd.DataFrame(rows)
out_csv = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\study_7ch_covariance\results_csv\physionet_20subj_motorstrip.csv")
df.to_csv(out_csv, index=False, encoding="utf-8-sig")
print("\n=== 20-SUBJECT SUMMARY ===")
print(df[["ba_16ch", "ba_5ch_csp", "ba_7ch_strip_ts", "ba_7ch_strip_fb"]].mean())
print(f"AUC: 16ch={df['auc_16ch'].mean():.4f} -> 7ch_Strip_FB={df['auc_7ch_strip_fb'].mean():.4f}")
t, p = ttest_rel(df["ba_7ch_strip_fb"], df["ba_16ch"])
wins = int((df["ba_7ch_strip_fb"] >= df["ba_16ch"]).sum())
print(f"7ch_Strip_FB vs 16ch: Δ = +{df['ba_7ch_strip_fb'].mean() - df['ba_16ch'].mean():.2f}%p | Win/Tie: {wins}/20 | t={t:.3f}, p={p:.4f}")
