# -*- coding: utf-8 -*-
"""
Experiment 1: Covariance Matrix Condition Number, Eigenvalue Spectrum Distortion,
OAS / Ledoit-Wolf Shrinkage Stability, and Cross-Session Riemannian Drift Analysis
(16ch Full vs 7ch Sensorimotor on Subject OYJ).
"""
from __future__ import annotations

import json
from pathlib import Path
import numpy as np
import pandas as pd
from scipy import stats
from sklearn.covariance import ledoit_wolf, oas

from oyj_dataset import (
    FS,
    load_or_build_oyj_dataset,
    extract_spatial_view,
)

OUT_DIR = Path(__file__).resolve().parent / "results"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def compute_cov_metrics_for_batch(X: np.ndarray) -> dict[str, np.ndarray]:
    """
    X: (N, C, T) zero-mean bandpass filtered EEG in microvolts.
    Computes per-trial:
      - log10_cond_raw: log10(lambda_max / max(lambda_min, 1e-20))
      - log10_cond_oas: log10 condition number after OAS shrinkage
      - oas_alpha: analytical OAS optimal shrinkage coefficient in [0, 1]
      - lw_alpha: analytical Ledoit-Wolf optimal shrinkage coefficient in [0, 1]
      - erank: entropy-based effective rank (Roy & Vetterli 2007)
      - erank_ratio: erank / C
      - top1_var_share: lambda_max / trace(Sigma) (how much a single dominant mode monopolizes variance)
      - min_eig_rel: lambda_min / (trace(Sigma)/C)
      - near_singular_1e4: indicator whether min_eig_rel < 1e-4
      - norm_eigvals: (N, C) descending trace-normalized eigenvalues (sum = 1)
    """
    N, C, T = X.shape
    log10_cond_raw = np.empty(N, dtype=np.float64)
    log10_cond_oas = np.empty(N, dtype=np.float64)
    oas_alpha = np.empty(N, dtype=np.float64)
    lw_alpha = np.empty(N, dtype=np.float64)
    erank = np.empty(N, dtype=np.float64)
    top1_share = np.empty(N, dtype=np.float64)
    min_eig_rel = np.empty(N, dtype=np.float64)
    norm_eigvals = np.empty((N, C), dtype=np.float64)

    for i in range(N):
        xi = X[i].astype(np.float64)  # (C, T)
        cov = (xi @ xi.T) / float(T)
        cov = 0.5 * (cov + cov.T)

        eigs = np.linalg.eigvalsh(cov)[::-1]  # descending
        l_max = max(float(eigs[0]), 1e-30)
        l_min_pos = max(float(eigs[-1]), 1e-30)
        mean_eig = max(float(np.mean(eigs)), 1e-30)

        log10_cond_raw[i] = np.log10(l_max / l_min_pos)
        min_eig_rel[i] = float(eigs[-1]) / mean_eig

        eigs_clipped = np.maximum(eigs, 0.0)
        total_tr = max(float(np.sum(eigs_clipped)), 1e-30)
        p = eigs_clipped / total_tr
        norm_eigvals[i] = p
        top1_share[i] = float(p[0])

        pos_p = p[p > 1e-30]
        H = -float(np.sum(pos_p * np.log(pos_p)))
        erank[i] = np.exp(H)

        # Analytical OAS & Ledoit-Wolf on (T_samples, C_features)
        cov_oas, a_oas = oas(xi.T, assume_centered=True)
        _, a_lw = ledoit_wolf(xi.T, assume_centered=True)
        oas_alpha[i] = float(a_oas)
        lw_alpha[i] = float(a_lw)

        eigs_oas = np.linalg.eigvalsh(cov_oas)[::-1]
        log10_cond_oas[i] = np.log10(max(float(eigs_oas[0]), 1e-30) / max(float(eigs_oas[-1]), 1e-30))

    return {
        "log10_cond_raw": log10_cond_raw,
        "log10_cond_oas": log10_cond_oas,
        "oas_alpha": oas_alpha,
        "lw_alpha": lw_alpha,
        "erank": erank,
        "erank_ratio": erank / float(C),
        "top1_var_share": top1_share,
        "min_eig_rel": min_eig_rel,
        "ill_cond_1e4": (min_eig_rel < 1e-4).astype(np.float64),
        "singular_1e6": (min_eig_rel < 1e-6).astype(np.float64),
        "norm_eigvals": norm_eigvals,
    }


def log_euclidean_mean_and_drift(X: np.ndarray, sessions: np.ndarray) -> dict[str, float]:
    """
    Computes inter-session covariance drift in Log-Euclidean metric (normalized per dimension)
    using OAS-regularized trace-normalized trial covariances so scale differences and dimension C
    are fairly normalized: d_LE(A, B) / sqrt(C) = || logm(A) - logm(B) ||_F / sqrt(C).
    """
    N, C, T = X.shape
    log_covs = np.empty((N, C, C), dtype=np.float64)
    for i in range(N):
        xi = X[i].astype(np.float64)
        c_oas, _ = oas(xi.T, assume_centered=True)
        # Trace normalize so average eigenvalue = 1.0
        c_norm = c_oas / max(np.trace(c_oas) / float(C), 1e-30)
        vals, vecs = np.linalg.eigh(0.5 * (c_norm + c_norm.T))
        vals = np.maximum(vals, 1e-12)
        log_covs[i] = vecs @ np.diag(np.log(vals)) @ vecs.T

    uniq_s = sorted(np.unique(sessions))
    sess_means = [np.mean(log_covs[sessions == s], axis=0) for s in uniq_s]

    pairwise_dists = []
    for a in range(len(sess_means)):
        for b in range(a + 1, len(sess_means)):
            diff = sess_means[a] - sess_means[b]
            d = float(np.linalg.norm(diff, ord="fro") / np.sqrt(C))
            pairwise_dists.append(d)

    return {
        "n_sessions": len(uniq_s),
        "mean_intersession_drift": float(np.mean(pairwise_dists)),
        "std_intersession_drift": float(np.std(pairwise_dists)),
    }


def main() -> None:
    payload = load_or_build_oyj_dataset()
    offline = payload["offline"]
    online = payload["online"]

    X16_off_mu = np.stack([r["mi_mu"] for r in offline], axis=0)      # (1200, 16, 750)
    sess_off = np.array([r["session"] for r in offline])
    X16_on_mu = np.stack([r["mi_mu"] for r in online], axis=0)        # (N_on, 16, 250)
    sess_on = np.array([r["session"] for r in online])

    configs = [
        ("16ch_NoCAR", "16ch", "nocar"),
        ("16ch_GlobalCAR", "16ch", "global_car"),
        ("7ch_NoCAR", "7ch", "nocar"),
        ("7ch_LocalCAR", "7ch", "local_car"),
    ]

    summary_rows = []
    eigen_rows = []
    session_paired_rows = []

    # 1. Offline Window Sweep: 0.25s, 0.50s, 1.00s, 2.00s (starting at 0.0s)
    for win_s in (0.25, 0.50, 1.00, 2.00):
        n_samp = int(round(win_s * FS))
        X_win = X16_off_mu[:, :, :n_samp]

        for cfg_name, ch_mode, ref_mode in configs:
            Xv = extract_spatial_view(X_win, channels=ch_mode, ref_mode=ref_mode)
            m = compute_cov_metrics_for_batch(Xv)
            C = Xv.shape[1]

            summary_rows.append({
                "domain": "offline_1200",
                "window_s": win_s,
                "n_samples": n_samp,
                "config": cfg_name,
                "n_channels": C,
                "cov_free_params": C * (C + 1) // 2,
                "mean_log10_cond_raw": float(np.mean(m["log10_cond_raw"])),
                "median_log10_cond_raw": float(np.median(m["log10_cond_raw"])),
                "std_log10_cond_raw": float(np.std(m["log10_cond_raw"])),
                "mean_log10_cond_oas": float(np.mean(m["log10_cond_oas"])),
                "mean_oas_alpha": float(np.mean(m["oas_alpha"])),
                "std_oas_alpha": float(np.std(m["oas_alpha"])),
                "mean_lw_alpha": float(np.mean(m["lw_alpha"])),
                "mean_erank": float(np.mean(m["erank"])),
                "mean_erank_ratio": float(np.mean(m["erank_ratio"])),
                "mean_top1_var_share": float(np.mean(m["top1_var_share"])),
                "ill_cond_rate_pct": float(np.mean(m["ill_cond_1e4"]) * 100.0),
                "singular_rate_pct": float(np.mean(m["singular_1e6"]) * 100.0),
            })

            if win_s == 0.50:
                mean_eig = np.mean(m["norm_eigvals"], axis=0)
                q25_eig = np.percentile(m["norm_eigvals"], 25, axis=0)
                q75_eig = np.percentile(m["norm_eigvals"], 75, axis=0)
                for k in range(C):
                    eigen_rows.append({
                        "domain": "offline_0.5s",
                        "config": cfg_name,
                        "eig_index": k + 1,
                        "mean_norm_eig": float(mean_eig[k]),
                        "q25_norm_eig": float(q25_eig[k]),
                        "q75_norm_eig": float(q75_eig[k]),
                    })

    # 2. Online Real-Time 0.50s Window across all intact sessions
    n_05 = int(round(0.50 * FS))
    X_on_05 = X16_on_mu[:, :, :n_05]
    online_metrics_cache = {}
    for cfg_name, ch_mode, ref_mode in configs:
        Xv = extract_spatial_view(X_on_05, channels=ch_mode, ref_mode=ref_mode)
        m = compute_cov_metrics_for_batch(Xv)
        online_metrics_cache[cfg_name] = m
        C = Xv.shape[1]

        summary_rows.append({
            "domain": "online_all",
            "window_s": 0.50,
            "n_samples": n_05,
            "config": cfg_name,
            "n_channels": C,
            "cov_free_params": C * (C + 1) // 2,
            "mean_log10_cond_raw": float(np.mean(m["log10_cond_raw"])),
            "median_log10_cond_raw": float(np.median(m["log10_cond_raw"])),
            "std_log10_cond_raw": float(np.std(m["log10_cond_raw"])),
            "mean_log10_cond_oas": float(np.mean(m["log10_cond_oas"])),
            "mean_oas_alpha": float(np.mean(m["oas_alpha"])),
            "std_oas_alpha": float(np.std(m["oas_alpha"])),
            "mean_lw_alpha": float(np.mean(m["lw_alpha"])),
            "mean_erank": float(np.mean(m["erank"])),
            "mean_erank_ratio": float(np.mean(m["erank_ratio"])),
            "mean_top1_var_share": float(np.mean(m["top1_var_share"])),
            "ill_cond_rate_pct": float(np.mean(m["ill_cond_1e4"]) * 100.0),
            "singular_rate_pct": float(np.mean(m["singular_1e6"]) * 100.0),
        })

        mean_eig = np.mean(m["norm_eigvals"], axis=0)
        q25_eig = np.percentile(m["norm_eigvals"], 25, axis=0)
        q75_eig = np.percentile(m["norm_eigvals"], 75, axis=0)
        for k in range(C):
            eigen_rows.append({
                "domain": "online_0.5s",
                "config": cfg_name,
                "eig_index": k + 1,
                "mean_norm_eig": float(mean_eig[k]),
                "q25_norm_eig": float(q25_eig[k]),
                "q75_norm_eig": float(q75_eig[k]),
            })

        for s in sorted(np.unique(sess_on)):
            mask = (sess_on == s)
            session_paired_rows.append({
                "session": s,
                "config": cfg_name,
                "mean_log10_cond_raw": float(np.mean(m["log10_cond_raw"][mask])),
                "mean_log10_cond_oas": float(np.mean(m["log10_cond_oas"][mask])),
                "mean_oas_alpha": float(np.mean(m["oas_alpha"][mask])),
                "std_oas_alpha": float(np.std(m["oas_alpha"][mask])),
                "mean_erank_ratio": float(np.mean(m["erank_ratio"][mask])),
                "ill_cond_rate_pct": float(np.mean(m["ill_cond_1e4"][mask]) * 100.0),
            })

    # 3. Cross-Session Covariance Drift (All 25 Longitudinal Sessions Combined @ 0.5s)
    X_all_05 = np.concatenate([X16_off_mu[:, :, :n_05], X_on_05], axis=0)
    sess_all = np.concatenate([sess_off, sess_on], axis=0)
    drift_stats = {}
    for cfg_name, ch_mode, ref_mode in [
        ("16ch_NoCAR", "16ch", "nocar"),
        ("16ch_GlobalCAR", "16ch", "global_car"),
        ("7ch_NoCAR", "7ch", "nocar"),
        ("7ch_LocalCAR", "7ch", "local_car"),
    ]:
        Xv = extract_spatial_view(X_all_05, channels=ch_mode, ref_mode=ref_mode)
        drift_stats[cfg_name] = log_euclidean_mean_and_drift(Xv, sess_all)

    df_summary = pd.DataFrame(summary_rows)
    df_eigen = pd.DataFrame(eigen_rows)
    df_sess = pd.DataFrame(session_paired_rows)

    df_summary.to_csv(OUT_DIR / "exp1_covariance_summary.csv", index=False)
    df_eigen.to_csv(OUT_DIR / "exp1_eigen_spectra.csv", index=False)
    df_sess.to_csv(OUT_DIR / "exp1_online_session_covariance.csv", index=False)

    # Statistical paired tests across N online sessions: 16ch_NoCAR vs 7ch_NoCAR and 16ch_GlobalCAR vs 7ch_NoCAR
    piv_cond = df_sess.pivot(index="session", columns="config", values="mean_log10_cond_raw")
    piv_alpha = df_sess.pivot(index="session", columns="config", values="mean_oas_alpha")
    piv_erank = df_sess.pivot(index="session", columns="config", values="mean_erank_ratio")

    t_cond, p_cond = stats.ttest_rel(piv_cond["16ch_NoCAR"], piv_cond["7ch_NoCAR"])
    w_cond, wp_cond = stats.wilcoxon(piv_cond["16ch_NoCAR"], piv_cond["7ch_NoCAR"])
    t_alpha, p_alpha = stats.ttest_rel(piv_alpha["16ch_NoCAR"], piv_alpha["7ch_NoCAR"])
    t_erank, p_erank = stats.ttest_rel(piv_erank["7ch_NoCAR"], piv_erank["16ch_NoCAR"])

    stats_out = {
        "n_online_sessions": int(len(piv_cond)),
        "cond_16ch_NoCAR_vs_7ch_NoCAR": {
            "mean_16ch": float(piv_cond["16ch_NoCAR"].mean()),
            "mean_7ch": float(piv_cond["7ch_NoCAR"].mean()),
            "fold_reduction_kappa": float(10 ** (piv_cond["16ch_NoCAR"].mean() - piv_cond["7ch_NoCAR"].mean())),
            "paired_t": float(t_cond),
            "paired_p": float(p_cond),
            "wilcoxon_stat": float(w_cond),
            "wilcoxon_p": float(wp_cond),
        },
        "cond_16ch_GlobalCAR_vs_7ch_NoCAR": {
            "mean_16ch_car": float(piv_cond["16ch_GlobalCAR"].mean()),
            "mean_7ch_nocar": float(piv_cond["7ch_NoCAR"].mean()),
        },
        "oas_alpha_16ch_vs_7ch": {
            "mean_16ch": float(piv_alpha["16ch_NoCAR"].mean()),
            "mean_7ch": float(piv_alpha["7ch_NoCAR"].mean()),
            "paired_t": float(t_alpha),
            "paired_p": float(p_alpha),
        },
        "erank_ratio_7ch_vs_16ch": {
            "mean_7ch": float(piv_erank["7ch_NoCAR"].mean()),
            "mean_16ch": float(piv_erank["16ch_NoCAR"].mean()),
            "paired_t": float(t_erank),
            "paired_p": float(p_erank),
        },
        "intersession_drift_25sessions": drift_stats,
    }
    with open(OUT_DIR / "exp1_covariance_stats.json", "w", encoding="utf-8") as f:
        json.dump(stats_out, f, indent=2, ensure_ascii=False)

    print("\n=== [Exp 1] Covariance Stability Summary (0.5s Window) ===")
    print(df_summary[df_summary["window_s"] == 0.50][
        ["domain", "config", "cov_free_params", "mean_log10_cond_raw", "mean_log10_cond_oas",
         "mean_oas_alpha", "mean_erank_ratio", "ill_cond_rate_pct"]
    ].to_string(index=False))
    print("\n=== [Exp 1] Paired Tests across Online Sessions ===")
    print(json.dumps(stats_out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
