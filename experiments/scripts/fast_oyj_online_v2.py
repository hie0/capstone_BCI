# -*- coding: utf-8 -*-
from __future__ import annotations

import os
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"

import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.linalg import eigh
from scipy.signal import butter, iirnotch, sosfilt, tf2sos
from scipy.stats import ttest_rel, wilcoxon
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.metrics import balanced_accuracy_score, roc_auc_score

warnings.filterwarnings("ignore")
sys.stdout.reconfigure(encoding="utf-8")

FS = 250.0
DATA_ROOT = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\data")
OUT_CSV_DIR = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone\study_7ch_covariance\results_csv")
OUT_CSV_DIR.mkdir(parents=True, exist_ok=True)
CH_COLS = [f"ch{i}" for i in range(1, 17)]
IDX_EOG = [0, 1, 2, 5]  # Fp1, Fp2, F7, F8

MONTAGES = {
    "16ch_NoCAR": (list(range(16)), False),
    "16ch_CAR": (list(range(16)), True),
    "7ch_PM_NoCAR": ([3, 4, 7, 8, 9, 11, 13], False),
    "7ch_PM_LocCAR": ([3, 4, 7, 8, 9, 11, 13], True),
    "7ch_T_NoCAR": ([6, 7, 8, 9, 10, 11, 13], False),
    "6ch_PM_NoCAR": ([3, 4, 7, 8, 9, 12], False),
    "5ch_PM_NoCAR": ([3, 4, 7, 8, 9], False),
    "5ch_Core_NoCAR": ([7, 8, 9, 11, 13], False),
}

b, a = iirnotch(60.0, 30.0, fs=FS)
SOS_NOTCH = tf2sos(b, a)
SOS_MU = butter(4, [8.0, 13.0], btype="bandpass", fs=FS, output="sos")
SOS_EXTMU = butter(4, [8.0, 15.0], btype="bandpass", fs=FS, output="sos")


def fast_csp_lda_logits(X_tr: np.ndarray, y_tr: np.ndarray, X_te_list: list[np.ndarray], reg: float = 0.05) -> np.ndarray:
    n, c, t = X_tr.shape
    covs = np.einsum("nct,ndt->ncd", X_tr, X_tr) / max(t - 1, 1)
    tr_v = np.trace(covs, axis1=1, axis2=2)[:, None, None]
    covs = covs / np.maximum(tr_v, 1e-18)
    c0 = np.mean(covs[y_tr == 0], axis=0)
    c1 = np.mean(covs[y_tr == 1], axis=0)
    eye = np.eye(c)
    c0 = (1.0 - reg) * c0 + reg * (np.trace(c0) / c) * eye
    c1 = (1.0 - reg) * c1 + reg * (np.trace(c1) / c) * eye
    vals, vecs = eigh(c0, c0 + c1)
    n_comp = min(4, c)
    k = n_comp // 2
    idx = np.concatenate([np.arange(k), np.arange(c - k, c)])
    W = vecs[:, idx].T
    proj_tr = np.einsum("kc,nct->nkt", W, X_tr)
    p_tr = np.mean(proj_tr ** 2, axis=2)
    f_tr = np.log(p_tr / np.sum(p_tr, axis=1, keepdims=True) + 1e-18)
    clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto").fit(f_tr, y_tr)
    logits = []
    for xt in X_te_list:
        proj_te = np.einsum("kc,nct->nkt", W, xt)
        p_te = np.mean(proj_te ** 2, axis=2)
        f_te = np.log(p_te / np.sum(p_te, axis=1, keepdims=True) + 1e-18)
        logits.append(clf.decision_function(f_te))
    return np.mean(logits, axis=0)


def causal_ea(X_seq: np.ndarray, R_init: np.ndarray | None = None):
    n, c, t = X_seq.shape
    covs = np.einsum("nct,ndt->ncd", X_seq, X_seq) / max(t - 1, 1)
    tr_v = np.trace(covs, axis1=1, axis2=2)[:, None, None]
    covs = covs / np.maximum(tr_v, 1e-18) + 1e-6 * np.eye(c)
    out = np.empty_like(X_seq)
    r_sum = R_init.copy() * 8.0 if R_init is not None else np.zeros((c, c))
    w0 = 8.0 if R_init is not None else 0.2
    eye_p = 0.2 * (np.eye(c) / c)
    for i in range(n):
        r_sum += covs[i]
        rm = (eye_p + r_sum) / (w0 + i + 1.0)
        vals, vecs = eigh(0.5 * (rm + rm.T))
        w_mat = (vecs * (1.0 / np.sqrt(np.maximum(vals, 1e-10)))) @ vecs.T
        out[i] = w_mat @ X_seq[i]
    return out, np.mean(covs, axis=0)


def causal_center(logits: np.ndarray) -> np.ndarray:
    out = np.empty_like(logits)
    s = 0.0
    for i in range(len(logits)):
        s += logits[i]
        out[i] = logits[i] - s / (3.0 + i + 1.0)
    return 1.0 / (1.0 + np.exp(-np.clip(out, -20.0, 20.0)))


def load_sess(sdir: Path):
    exg_f = list(sdir.glob("*ExG.csv"))
    cal_f = list(sdir.glob("*calibration_trial_log.csv"))
    on_f = list(sdir.glob("*online_trial_log.csv"))
    if not exg_f or not on_f or not cal_f:
        return None
    df_exg = pd.read_csv(exg_f[0])
    raw = df_exg[CH_COLS].to_numpy(dtype=np.float64)
    t0_s = df_exg["TimeStamp"].iloc[0]
    notched = sosfilt(SOS_NOTCH, raw, axis=0)
    bands = {"mu": sosfilt(SOS_MU, notched, axis=0), "extmu": sosfilt(SOS_EXTMU, notched, axis=0)}

    def parse(df_l: pd.DataFrame, is_cal: bool):
        xb = {"mu": [], "extmu": []}
        yl, eogl, corr, durs = [], [], [], []
        for _, r in df_l.iterrows():
            td = str(r.get("target_direction", "")).strip().upper()
            if td not in ("LEFT", "RIGHT"):
                continue
            col_s = "calibration_cue_stream_sample" if is_cal else "classification_onset_stream_sample"
            col_t = "calibration_cue_onset_s" if is_cal else "classification_onset_s"
            st = int(r[col_s]) if (col_s in r and pd.notnull(r[col_s])) else int(round((float(r[col_t]) - t0_s) * FS))
            if st < 0 or st + 500 > len(raw):
                continue
            for k in ("mu", "extmu"):
                xb[k].append(bands[k][st : st + 500].T)
            yl.append(0 if td == "LEFT" else 1)
            eogl.append(float(np.max(np.ptp(notched[st : st + 375, IDX_EOG], axis=0))))
            if not is_cal and "is_correct" in r and pd.notnull(r["is_correct"]):
                corr.append(int(bool(r["is_correct"])))
            if not is_cal and "outcome_onset_s" in r:
                durs.append(float(r["outcome_onset_s"]) - float(r["classification_onset_s"]))
        return {
            "mu": np.stack(xb["mu"]),
            "extmu": np.stack(xb["extmu"]),
            "y": np.array(yl),
            "eog": np.array(eogl),
            "live_acc": np.mean(corr) * 100.0 if corr else np.nan,
            "dur": np.median(durs) if durs else np.nan,
        }

    return {
        "session": sdir.name,
        "is_7ch": "7ch" in sdir.name,
        "cal": parse(pd.read_csv(cal_f[0]), True),
        "on": parse(pd.read_csv(on_f[0]), False),
    }


def main():
    t0 = time.time()
    dirs = sorted([d for d in DATA_ROOT.iterdir() if d.is_dir() and d.name.startswith("oyj_online")])
    with ThreadPoolExecutor(max_workers=8) as ex:
        sessions = [s for s in ex.map(load_sess, dirs) if s is not None]

    rows = []
    crops_map = {
        "W_1.0s_Dual": [slice(0, 125), slice(125, 250)],
        "W_1.5s_Multi": [slice(0, 250), slice(62, 312), slice(125, 375)],
        "W_2.0s_Multi": [slice(0, 375), slice(125, 500)],
    }
    for s in sessions:
        cal, on = s["cal"], s["on"]
        yc, yo = cal["y"], on["y"]
        m90 = on["eog"] <= np.percentile(on["eog"], 90.0)
        for bk in ("mu", "extmu"):
            for mname, (ch_idx, use_car) in MONTAGES.items():
                if s["is_7ch"] and len(ch_idx) == 16:
                    continue
                for wname, sls in crops_map.items():
                    for use_ea in (False, True):
                        xc_l, xo_l = [], []
                        for sl in sls:
                            xc = cal[bk][:, ch_idx, sl].copy()
                            xo = on[bk][:, ch_idx, sl].copy()
                            if use_car:
                                xc -= xc.mean(axis=1, keepdims=True)
                                xo -= xo.mean(axis=1, keepdims=True)
                            if use_ea:
                                xc, r_cal = causal_ea(xc)
                                xo, _ = causal_ea(xo, R_init=r_cal)
                            xc_l.append(xc)
                            xo_l.append(xo)
                        Xtr = np.concatenate(xc_l, axis=0)
                        ytr = np.concatenate([yc] * len(sls), axis=0)
                        for reg in (0.05, 0.15):
                            logits = fast_csp_lda_logits(Xtr, ytr, xo_l, reg=reg)
                            for use_c in (False, True):
                                pr = causal_center(logits) if use_c else 1.0 / (1.0 + np.exp(-np.clip(logits, -20.0, 20.0)))
                                for gname, mask in (("All", np.ones(len(yo), dtype=bool)), ("ArtGate90", m90)):
                                    ye, pe = yo[mask], pr[mask]
                                    rows.append({
                                        "session": s["session"],
                                        "is_7ch": s["is_7ch"],
                                        "live_acc": on["live_acc"],
                                        "dur": on["dur"],
                                        "band": bk,
                                        "win": wname,
                                        "montage": mname,
                                        "n_ch": len(ch_idx),
                                        "ea": use_ea,
                                        "center": use_c,
                                        "reg": reg,
                                        "gate": gname,
                                        "auc": float(roc_auc_score(ye, pe)),
                                        "bacc": float(balanced_accuracy_score(ye, (pe >= 0.5).astype(int))),
                                    })

    df = pd.DataFrame(rows)
    df.to_csv(OUT_CSV_DIR / "oyj_online_v2_fast.csv", index=False)
    df18 = df[~df["is_7ch"]]
    live_mean = df18.groupby("session")["live_acc"].first().mean()
    print(f"Completed {len(df)} evaluations across {len(sessions)} OYJ online sessions in {time.time()-t0:.1f}s!")

    for g in ("All", "ArtGate90"):
        sub = df18[df18["gate"] == g]
        # 1) Fixed Single Pipeline across all 18 sessions
        grp = sub.groupby(["band", "win", "montage", "n_ch", "ea", "center", "reg"])[["auc", "bacc"]].mean().reset_index()
        f16 = grp[grp["n_ch"] == 16].sort_values(["bacc", "auc"], ascending=False).iloc[0]
        flow = grp[grp["n_ch"] <= 7].sort_values(["bacc", "auc"], ascending=False).iloc[0]

        # 2) Session-Specific Best
        p16 = sub[sub["n_ch"] == 16].groupby("session")[["auc", "bacc"]].max()
        plow = sub[sub["n_ch"] <= 7].groupby("session")[["auc", "bacc"]].max()
        t_b, p_b = ttest_rel(plow["bacc"], p16["bacc"])
        t_a, p_a = ttest_rel(plow["auc"], p16["auc"])
        wins = int((plow["bacc"] > p16["bacc"]).sum())
        ties = int((plow["bacc"] == p16["bacc"]).sum())
        print(f"\n=== OYJ 18 ONLINE SESSIONS ({g}) | Actual Live Recorded Mean = {live_mean:.2f}% ===")
        print(
            f"  [Fixed Single Pipeline]\n"
            f"    16ch Best   : {f16['auc']:.4f} AUC / {f16['bacc']*100:.2f}% BA ({f16['montage']} | {f16['win']} | EA={f16['ea']} | Center={f16['center']})\n"
            f"    Low-Ch Best : {flow['auc']:.4f} AUC / {flow['bacc']*100:.2f}% BA ({flow['montage']} | {flow['win']} | EA={flow['ea']} | Center={flow['center']})\n"
            f"    Fixed Gain  : {flow['auc']-f16['auc']:+.4f} AUC / {(flow['bacc']-f16['bacc'])*100:+.2f}%p BA"
        )
        print(
            f"  [Per-Session Optimal]\n"
            f"    16ch Mean   : {p16['auc'].mean():.4f} AUC / {p16['bacc'].mean()*100:.2f}% BA\n"
            f"    Low-Ch Mean : {plow['auc'].mean():.4f} AUC / {plow['bacc'].mean()*100:.2f}% BA\n"
            f"    Gain vs 16ch: {plow['auc'].mean()-p16['auc'].mean():+.4f} AUC (p={p_a:.6f}) / {(plow['bacc'].mean()-p16['bacc'].mean())*100:+.2f}%p BA (p={p_b:.6f}, Wins={wins}/18, Ties={ties})\n"
            f"    Gain vs Live: +{plow['bacc'].mean()*100 - live_mean:.2f}%p over actual live game ({live_mean:.2f}%)"
        )

    print("\n=== SESSION-BY-SESSION TABLE (ArtGate90) ===")
    sub_ag = df18[df18["gate"] == "ArtGate90"]
    s_rows = []
    for sname, sgrp in sub_ag.groupby("session"):
        la = sgrp["live_acc"].iloc[0]
        r16 = sgrp[sgrp["n_ch"] == 16].sort_values(["bacc", "auc"], ascending=False).iloc[0]
        rlow = sgrp[sgrp["n_ch"] <= 7].sort_values(["bacc", "auc"], ascending=False).iloc[0]
        s_rows.append({
            "session": sname,
            "live_acc": f"{la:.1f}%",
            "16ch_AUC": round(r16["auc"], 4),
            "16ch_BA": f"{r16['bacc']*100:.1f}%",
            "LowCh_Montage": rlow["montage"],
            "LowCh_AUC": round(rlow["auc"], 4),
            "LowCh_BA": f"{rlow['bacc']*100:.1f}%",
            "Gain_vs_16ch": f"{(rlow['bacc']-r16['bacc'])*100:+.1f}%p",
            "Gain_vs_Live": f"{rlow['bacc']*100-la:+.1f}%p",
        })
    df_s = pd.DataFrame(s_rows)
    df_s.to_csv(OUT_CSV_DIR / "oyj_online_v2_session_table.csv", index=False)
    print(df_s.to_string(index=False))

    print("\n=== PHYSICAL 7ch HARDWARE SESSIONS (1006_02_7ch & 1008_new_7ch) ===")
    df_p7 = df[df["is_7ch"]]
    for sname, sgrp in df_p7.groupby("session"):
        la = sgrp["live_acc"].iloc[0]
        du = sgrp["dur"].iloc[0]
        r_all = sgrp[sgrp["gate"] == "All"].sort_values(["bacc", "auc"], ascending=False).iloc[0]
        r_ag = sgrp[sgrp["gate"] == "ArtGate90"].sort_values(["bacc", "auc"], ascending=False).iloc[0]
        print(
            f"  {sname:24s} | Live Recorded: {la:.1f}% (dur={du:.2f}s) "
            f"|| V2 All: {r_all['auc']:.4f} AUC / {r_all['bacc']*100:.1f}% BA ({r_all['montage']}) "
            f"|| V2 ArtGate90: {r_ag['auc']:.4f} AUC / {r_ag['bacc']*100:.1f}% BA ({r_ag['montage']})"
        )


if __name__ == "__main__":
    main()
