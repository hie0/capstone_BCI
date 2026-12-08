# -*- coding: utf-8 -*-
"""
External Validation Expanded to 40 Subjects (S001~S040) on PhysioNet EEGBCI:
Downloads S021~S040 (Runs 4, 8, 12), runs exact 0%-leakage 2x2 Ablation,
merges with cached S001~S020 results, and reports 40-subject statistics & p-values.
"""
import warnings
from pathlib import Path
import mne
import numpy as np
import pandas as pd
from pyriemann.tangentspace import TangentSpace
from scipy.signal import butter, sosfiltfilt
from scipy.stats import ttest_rel, wilcoxon
from sklearn.covariance import oas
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


def bp(X, lo, hi, fs):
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


def apply_ea(covs):
    m = np.mean(covs, axis=0)
    ev, evec = np.linalg.eigh(m)
    ref = (evec * (np.maximum(ev, 1e-10) ** -0.5)) @ evec.T
    return np.einsum("ij,njk,kl->nil", ref, covs, ref)


def eval_2x2_subject(X, y, runs, fs):
    X_wb = bp(X, 8.0, 30.0, fs)
    c16 = compute_oas_covs(X_wb[:, IDX_16, :])
    c7 = compute_oas_covs(X_wb[:, IDX_7, :])
    c5 = compute_oas_covs(X_wb[:, IDX_5, :])

    splits = [(np.where(runs != r)[0], np.where(runs == r)[0]) for r in np.unique(runs)]

    def run_cond(covs, use_tta: bool):
        preds, yt = [], []
        for tr, te in splits:
            y_tr, y_te = y[tr], y[te]
            yt.extend(y_te)
            c_tr = apply_ea(covs[tr]) if use_tta else covs[tr]
            c_te = apply_ea(covs[te]) if use_tta else covs[te]
            ts = TangentSpace(metric="riemann")
            z_tr = ts.fit_transform(c_tr)
            z_te = ts.transform(c_te)
            clf = Pipeline([("sc", StandardScaler()), ("lr", LogisticRegression(C=0.5, max_iter=500))])
            clf.fit(z_tr, y_tr)
            scores = clf.decision_function(z_te)
            if use_tta:
                scores = scores - np.mean(scores)
            preds.extend((scores >= 0.0).astype(int))
        yt = np.asarray(yt)
        return balanced_accuracy_score(yt, np.asarray(preds)) * 100.0

    return {
        "16ch_base": run_cond(c16, False),
        "16ch_tta": run_cond(c16, True),
        "7ch_only": run_cond(c7, False),
        "7ch_tta": run_cond(c7, True),
        "5ch_only": run_cond(c5, False),
        "5ch_tta": run_cond(c5, True),
    }


df_prev = pd.read_csv(OUT_DIR / "physionet_20subj_2x2_ablation.csv")
new_rows = []
for sid in range(21, 41):
    try:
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
        res = eval_2x2_subject(X, y, runs, fs)
        res["subject"] = f"S{sid:03d}"
        new_rows.append(res)
        lo = max(res["5ch_only"], res["7ch_only"])
        lt = max(res["5ch_tta"], res["7ch_tta"])
        print(f"[S{sid:03d}] 16ch={res['16ch_base']:.1f}% | 16ch+TTA={res['16ch_tta']:.1f}% | LowOnly={lo:.1f}% | Low+TTA={lt:.1f}%")
    except Exception as e:
        print(f"[S{sid:03d}] ERROR: {e}")

df_new = pd.DataFrame(new_rows)[["subject", "16ch_base", "16ch_tta", "7ch_only", "7ch_tta", "5ch_only", "5ch_tta"]]
df_all = pd.concat([df_prev, df_new], ignore_index=True)
df_all["low_only"] = df_all[["5ch_only", "7ch_only"]].max(axis=1)
df_all["low_only_ch"] = np.where(df_all["7ch_only"] >= df_all["5ch_only"], "7ch", "5ch")
df_all["low_tta"] = df_all[["5ch_tta", "7ch_tta"]].max(axis=1)
df_all["low_tta_ch"] = np.where(df_all["7ch_tta"] >= df_all["5ch_tta"], "7ch", "5ch")

out_csv = OUT_DIR / "physionet_40subj_2x2_ablation.csv"
df_all.to_csv(out_csv, index=False, encoding="utf-8-sig")

print(f"\n=== ALL {len(df_all)} SUBJECTS SUMMARY ===")
for c in ["16ch_base", "16ch_tta", "low_only", "low_tta", "7ch_only", "7ch_tta"]:
    print(f"  {c:12s}: {df_all[c].mean():.2f}% ± {df_all[c].std():.2f}%")

print("\n=== PAIRED P-VALUES (vs 16ch_base, N=40) ===")
for c in ["16ch_tta", "low_only", "low_tta", "7ch_only", "7ch_tta"]:
    t, pt = ttest_rel(df_all[c], df_all["16ch_base"])
    _, pw = wilcoxon(df_all[c], df_all["16ch_base"])
    diff = df_all[c].mean() - df_all["16ch_base"].mean()
    wins = int((df_all[c] >= df_all["16ch_base"]).sum())
    print(f"  {c:10s} vs 16ch_base: diff={diff:+.2f}%p | Win/Tie={wins}/{len(df_all)} | t={t:.3f}, p_ttest={pt:.4e}, p_wilcoxon={pw:.4e}")

t_tta, p_tta = ttest_rel(df_all["low_tta"], df_all["low_only"])
_, pw_tta = wilcoxon(df_all["low_tta"], df_all["low_only"])
print(f"\n=== low_tta vs low_only (N=40) ===")
print(f"  diff={df_all['low_tta'].mean()-df_all['low_only'].mean():+.2f}%p | t={t_tta:.3f}, p_ttest={p_tta:.4e}, p_wilcoxon={pw_tta:.4e}")
