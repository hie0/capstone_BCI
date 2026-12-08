# -*- coding: utf-8 -*-
"""
Step 1: All-4-Subjects (WMJ, OYJ, KGE, KHY) Raw Dataset Builder,
Covariance Condition Number Analysis, and Run-by-Run Quality Scan.
Strictly leak-free, directly from raw ExG.csv + Marker.csv + trial_log.csv.
"""
from __future__ import annotations

import pickle
import re
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.signal import butter, iirnotch, sosfilt, tf2sos
from sklearn.covariance import oas
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.metrics import balanced_accuracy_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold

warnings.filterwarnings("ignore")
sys.stdout.reconfigure(encoding="utf-8")

FS = 250.0
DATA_ROOT = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\data")
CACHE_4SUBJ = Path(
    r"C:\Users\hsshi\.gemini\antigravity\brain\91b970de-aab5-4767-8eff-5dba214c0abc\scratch\all4_subjects_clean_v1.pkl"
)
OUT_DIR = Path(__file__).resolve().parent / "results_4subj"
OUT_DIR.mkdir(parents=True, exist_ok=True)

ALL_CHANNELS_16 = [
    "Fp1", "Fp2", "F7", "F3", "F4", "F8",
    "T7", "C3", "Cz", "C4", "T8",
    "P7", "Pz", "P8", "O1", "O2",
]
CH_COLS = [f"ch{i}" for i in range(1, 17)]

# Channel Montages
MONTAGES = {
    "16ch": list(range(16)),
    "8ch_Motor": [3, 4, 6, 7, 8, 9, 10, 12],     # F3, F4, T7, C3, Cz, C4, T8, Pz
    "8ch_PM_Par": [3, 4, 7, 8, 9, 11, 12, 13],   # F3, F4, C3, Cz, C4, P7, Pz, P8
    "7ch_T": [6, 7, 8, 9, 10, 11, 13],           # T7, C3, Cz, C4, T8, P7, P8 (Original 7ch)
    "7ch_PM": [3, 4, 7, 8, 9, 11, 13],           # F3, F4, C3, Cz, C4, P7, P8 (Premotor+Motor+Parietal+Cz)
    "6ch_PM": [3, 4, 7, 9, 11, 13],              # F3, F4, C3, C4, P7, P8
    "5ch_Core": [6, 7, 8, 9, 10],                # T7, C3, Cz, C4, T8
    "5ch_PM_Core": [3, 4, 7, 8, 9],              # F3, F4, C3, Cz, C4
}

# Reference curated runs from each subject's experimental logs
REF_CURATED_RUNS = {
    "WMJ": {"wmj_0811": {1, 2, 3}, "wmj_0820": {1, 2, 3}},
    "KGE": {"kge_0804": {1, 2, 3, 5}, "kge_0813": {1, 2, 4}, "kge_0820": {1, 2, 3}},
    "KHY": {"khy_0811": {1, 2, 3, 4, 5}, "khy_0819": {1, 2, 3, 4, 5}},
    "OYJ": {"oyj_0805": {1, 2, 3}, "oyj_0819": {1, 3, 4}},
}


def make_notch(freq=60.0, q=30.0):
    b, a = iirnotch(w0=freq, Q=q, fs=FS)
    return tf2sos(b, a)


def make_band(low, high, order=4):
    return butter(order, [low, high], btype="bandpass", fs=FS, output="sos")


SOS_NOTCH = make_notch(60.0, 30.0)
BAND_DEFS = {
    "mu_8_13": make_band(8.0, 13.0),
    "extmu_8_15": make_band(8.0, 15.0),
    "hi_mu_10_15": make_band(10.0, 15.0),
    "low_beta_12_20": make_band(12.0, 20.0),
    "beta_13_30": make_band(13.0, 30.0),
    "smr_8_30": make_band(8.0, 30.0),
    "broad_8_40": make_band(8.0, 40.0),
}


def fix_timestamps(df_exg: pd.DataFrame) -> np.ndarray:
    ts = df_exg["TimeStamp"].to_numpy(dtype=np.float64, copy=True)
    diffs = np.diff(ts)
    for idx in np.where(diffs < 0)[0]:
        ts[idx + 1 :] += (ts[idx] + (1.0 / FS) - ts[idx + 1])
    return ts


def build_or_load_4subjects(force_rebuild: bool = False) -> dict:
    if CACHE_4SUBJ.exists() and not force_rebuild:
        print(f"Loading cached 4-subject dataset from {CACHE_4SUBJ}...")
        with open(CACHE_4SUBJ, "rb") as f:
            return pickle.load(f)

    t_start = time.time()
    subj_dirs = {
        "WMJ": DATA_ROOT / "wmj_offline_data",
        "KGE": DATA_ROOT / "kge_offline_data",
        "KHY": DATA_ROOT / "khy_offline_data",
        "OYJ": DATA_ROOT / "oyj_offline_data",
    }

    # Extract [-2.2s, +4.4s] around task onset (markers 21/22):
    # Pre-cue fixation is [-2.2s, -0.7s] -> indices [0 : 375]
    # Cue is [-0.7s, 0.0s]               -> indices [375 : 550]
    # Active MI is [0.0s, +3.0s]         -> indices [550 : 1300]
    # Post-MI Rest (PMBR) is [+3.0s, +4.4s] -> indices [1300 : 1650]
    n_pre = int(round(2.2 * FS))   # 550 samples before MI onset
    n_post = int(round(4.4 * FS))  # 1100 samples after MI onset
    total_len = n_pre + n_post     # 1650 samples

    records = []
    for subj, sdir in subj_dirs.items():
        for sf in sorted([d for d in sdir.iterdir() if d.is_dir()]):
            exg_files = list(sf.glob("*ExG.csv"))
            mk_files = list(sf.glob("*Marker.csv"))
            tlog_files = list(sf.glob("*trial_log.csv"))
            if not (exg_files and mk_files and tlog_files):
                continue

            print(f"Parsing {subj} / {sf.name}...", flush=True)
            df_exg = pd.read_csv(exg_files[0])
            df_mk = pd.read_csv(mk_files[0])
            df_tlog = pd.read_csv(tlog_files[0])

            ts = fix_timestamps(df_exg)
            raw_uv = df_exg[CH_COLS].to_numpy(dtype=np.float64)  # in uV
            notched = sosfilt(SOS_NOTCH, raw_uv, axis=0)

            filtered_streams = {
                bname: sosfilt(bsos, notched, axis=0).astype(np.float32)
                for bname, bsos in BAND_DEFS.items()
            }
            broad_1_40 = sosfilt(make_band(1.0, 40.0), notched, axis=0).astype(np.float32)

            df_mk["code_num"] = df_mk["Code"].astype(str).map(
                lambda s: int(m.group(1)) if (m := re.search(r"(\d+)", s)) else -1
            )
            marks = df_mk.sort_values("TimeStamp").reset_index(drop=True)

            # Determine run boundaries via 101..105 / 201..205 if available, else fallback to trial_log
            tasks = marks[marks["code_num"].isin([21, 22])].reset_index(drop=True)
            n_trials = min(len(tasks), len(df_tlog))

            for i in range(n_trials):
                row_m = tasks.iloc[i]
                st = int(np.searchsorted(ts, float(row_m["TimeStamp"]), side="left"))
                if st - n_pre < 0 or st + n_post > len(ts):
                    continue

                run_id = int(df_tlog.loc[i, "run"])
                lbl = 0 if int(row_m["code_num"]) == 21 else 1
                sname = sf.name
                is_ref_curated = run_id in REF_CURATED_RUNS.get(subj, {}).get(sname, set())

                # Artifact metrics during [0, 2.0s] MI
                mi_seg_broad = broad_1_40[st : st + 500].T  # (16, 500)
                fp_ptp = float(np.max(np.ptp(mi_seg_broad[[0, 1], :], axis=1)))
                occ_pow = float(np.mean(mi_seg_broad[[14, 15], :] ** 2))

                bands_epoch = {
                    bname: stream[st - n_pre : st + n_post].T  # (16, 1650) float32
                    for bname, stream in filtered_streams.items()
                }

                records.append({
                    "subject": subj,
                    "session": sname,
                    "run": run_id,
                    "session_run": f"{sname}_R{run_id}",
                    "trial_idx": i,
                    "label": lbl,
                    "is_ref_curated": is_ref_curated,
                    "fp_ptp_uv": fp_ptp,
                    "occ_pow_uv2": occ_pow,
                    "bands": bands_epoch,
                })

    CACHE_4SUBJ.parent.mkdir(parents=True, exist_ok=True)
    payload = {"records": records, "n_pre": n_pre, "fs": FS}
    with open(CACHE_4SUBJ, "wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"Saved {len(records)} trials across 4 subjects in {time.time() - t_start:.1f}s.")
    return payload


def analyze_4subj_covariance_and_runs(payload: dict):
    records = payload["records"]
    n_pre = payload["n_pre"]  # 550 is t=0.0s

    # 1. Covariance Condition Number Analysis (0.5s Mu 8-13Hz: [0.5s, 1.0s]) across ALL 4 SUBJECTS
    print("\n" + "=" * 75)
    print("PART 1: 4-SUBJECT COVARIANCE CONDITION NUMBER STABILIZATION (0.5s Mu 8-13Hz)")
    print("=" * 75)
    s0, s1 = n_pre + int(0.5 * FS), n_pre + int(1.0 * FS)  # 125 samples
    cov_rows = []
    for r in records:
        x16 = r["bands"]["mu_8_13"][:, s0:s1].astype(np.float64)
        for mname in ["16ch", "8ch_PM_Par", "7ch_T", "7ch_PM", "5ch_Core"]:
            idx = MONTAGES[mname]
            xm = x16[idx, :]
            T = xm.shape[1]
            scm = (xm @ xm.T) / float(T)
            evals = np.linalg.eigvalsh(scm)
            evals_pos = np.maximum(evals, 1e-30)
            cond = float(evals_pos[-1] / evals_pos[0])
            log10_cond = float(np.log10(cond))
            _, shrinkage = oas(xm.T, assume_centered=True)
            cov_rows.append({
                "subject": r["subject"],
                "montage": mname,
                "log10_cond": log10_cond,
                "ill_cond_1e4": float(log10_cond > 4.0),
                "oas_shrinkage": float(shrinkage),
            })

    df_cov = pd.DataFrame(cov_rows)
    summary_cov = df_cov.groupby(["subject", "montage"]).agg(
        n_trials=("log10_cond", "count"),
        mean_log10_cond=("log10_cond", "mean"),
        ill_cond_pct=("ill_cond_1e4", lambda s: 100.0 * np.mean(s)),
        mean_oas_alpha=("oas_shrinkage", "mean"),
    ).reset_index()
    summary_cov.to_csv(OUT_DIR / "cov_stability_4subjects.csv", index=False)
    print(summary_cov.to_string(index=False))

    # 2. Run-by-run 5-Fold CV scan per subject across candidate bands/windows
    print("\n" + "=" * 75)
    print("PART 2: RUN-BY-RUN QUALITY SCAN ACROSS ALL 4 SUBJECTS")
    print("=" * 75)
    subj_default_cfg = {
        "WMJ": ("hi_mu_10_15", 0.0, 2.0),
        "OYJ": ("hi_mu_10_15", 0.0, 2.0),
        "KGE": ("extmu_8_15", 1.0, 2.5),
        "KHY": ("broad_8_40", 0.0, 1.0),
    }

    run_rows = []
    for subj in ["WMJ", "OYJ", "KGE", "KHY"]:
        bname, t0_s, t1_s = subj_default_cfg[subj]
        i0, i1 = n_pre + int(t0_s * FS), n_pre + int(t1_s * FS)
        s_recs = [r for r in records if r["subject"] == subj]
        for srun in sorted(set(r["session_run"] for r in s_recs)):
            r_recs = [r for r in s_recs if r["session_run"] == srun]
            if len(r_recs) < 20:
                continue
            y = np.array([r["label"] for r in r_recs])
            if len(np.unique(y)) < 2:
                continue

            # Evaluate 7ch_PM and 16ch quick Regularized Tangent-Log-Diag + OffDiag (OAS Cov -> Logm -> sLDA)
            scores = {}
            for mname in ["16ch", "7ch_PM", "7ch_T"]:
                idx = MONTAGES[mname]
                X = np.stack([r["bands"][bname][idx, i0:i1] for r in r_recs], axis=0).astype(np.float64)
                skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
                oof = np.zeros(len(y))
                for tr, te in skf.split(X, y):
                    # Log-Euclidean covariance features
                    def log_cov_feat(arr):
                        out = []
                        for xi in arr:
                            c, _ = oas(xi.T, assume_centered=True)
                            c = c / (np.trace(c) / c.shape[0] + 1e-24)
                            vals, vecs = np.linalg.eigh(c)
                            vals = np.maximum(vals, 1e-6)
                            lc = vecs @ np.diag(np.log(vals)) @ vecs.T
                            iu = np.triu_indices(c.shape[0])
                            out.append(lc[iu])
                        return np.asarray(out)

                    ftr = log_cov_feat(X[tr])
                    fte = log_cov_feat(X[te])
                    clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
                    clf.fit(ftr, y[tr])
                    oof[te] = clf.predict_proba(fte)[:, 1]
                scores[mname] = roc_auc_score(y, oof)

            run_rows.append({
                "subject": subj,
                "session_run": srun,
                "n_trials": len(r_recs),
                "is_ref_curated": r_recs[0]["is_ref_curated"],
                "fp_ptp_uv": np.mean([r["fp_ptp_uv"] for r in r_recs]),
                "auc_16ch": scores["16ch"],
                "auc_7ch_PM": scores["7ch_PM"],
                "auc_7ch_T": scores["7ch_T"],
            })

    df_runs = pd.DataFrame(run_rows)
    df_runs.to_csv(OUT_DIR / "run_quality_4subjects.csv", index=False)
    for subj in ["WMJ", "OYJ", "KGE", "KHY"]:
        print(f"\n--- {subj} Runs ---")
        print(df_runs[df_runs["subject"] == subj].sort_values("auc_7ch_PM", ascending=False).to_string(index=False))


if __name__ == "__main__":
    data = build_or_load_4subjects(force_rebuild=True)
    analyze_4subj_covariance_and_runs(data)
