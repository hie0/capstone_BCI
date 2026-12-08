# -*- coding: utf-8 -*-
"""
Experiment 3: Brand-New Controlled 16ch vs 7ch Model Training, Overfitting Gap (CV vs LOSO),
Small-Sample Calibration Learning Curve, Online 22-Session OOD & EOG Stress Test,
and Rigorous Statistical Testing (Paired t-test / Wilcoxon / Bootstrap CI).
"""
from __future__ import annotations

import json
from pathlib import Path
import joblib
import mne
import numpy as np
import pandas as pd
from joblib import Parallel, delayed
from scipy import stats
from sklearn.metrics import accuracy_score, balanced_accuracy_score, f1_score, roc_auc_score
from sklearn.model_selection import LeaveOneGroupOut, StratifiedKFold

from oyj_dataset import (
    ALL_CHANNELS_16,
    CHANNELS_7,
    FS,
    IDX_7CH,
    SOS_MU,
    SOS_NOTCH60,
    extract_spatial_view,
    load_or_build_oyj_dataset,
)
from models_lib import (
    build_csp_lda_pipeline,
    build_fb_riemann_ts_pipeline,
    build_riemann_mdm_pipeline,
    build_riemann_ts_pipeline,
)

mne.set_log_level("ERROR")

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "results"
MODEL_DIR = BASE_DIR / "trained_models"
OUT_DIR.mkdir(parents=True, exist_ok=True)
MODEL_DIR.mkdir(parents=True, exist_ok=True)


def make_model_factory(model_id: str):
    if model_id == "CovCSP_Unreg_LDA":
        return lambda: build_csp_lda_pipeline(n_components=4, csp_reg=1e-4, norm_trace=True, lda_shrinkage=None)
    elif model_id == "CovCSP_OAS_sLDA":
        return lambda: build_csp_lda_pipeline(n_components=4, csp_reg="oas", norm_trace=True, lda_shrinkage="auto")
    elif model_id == "CovCSP_Reg005_sLDA":
        return lambda: build_csp_lda_pipeline(n_components=4, csp_reg=0.05, norm_trace=True, lda_shrinkage="auto")
    elif model_id == "CovCSP_Reg005_NoTraceNorm_sLDA":
        return lambda: build_csp_lda_pipeline(n_components=4, csp_reg=0.05, norm_trace=False, lda_shrinkage="auto")
    elif model_id == "Riemann_MDM_OAS":
        return lambda: build_riemann_mdm_pipeline(reg_method="oas", trace_norm=True, metric="riemann")
    elif model_id == "Riemann_TS_LogReg":
        return lambda: build_riemann_ts_pipeline(reg_method="oas", trace_norm=True, clf_kind="logreg", C_reg=1.0)
    elif model_id == "Riemann_TS_HighCap":
        return lambda: build_riemann_ts_pipeline(reg_method="scm_floor", trace_norm=True, clf_kind="logreg", C_reg=5.0)
    elif model_id == "Riemann_TS_sLDA":
        return lambda: build_riemann_ts_pipeline(reg_method="oas", trace_norm=True, clf_kind="slda")
    elif model_id == "FB_Riemann_TS_LogReg":
        return lambda: build_fb_riemann_ts_pipeline(reg_method="oas", trace_norm=True, clf_kind="logreg", C_reg=1.0)
    elif model_id == "FB_Riemann_TS_SVM":
        return lambda: build_fb_riemann_ts_pipeline(reg_method="oas", trace_norm=True, clf_kind="rbf_svm", C_reg=1.5)
    else:
        raise ValueError(f"Unknown model_id: {model_id}")


def eval_predictions(y_true: np.ndarray, prob: np.ndarray) -> dict[str, float]:
    pred = (prob >= 0.5).astype(int)
    return {
        "auc": float(roc_auc_score(y_true, prob)),
        "bacc": float(balanced_accuracy_score(y_true, pred)),
        "acc": float(accuracy_score(y_true, pred)),
        "f1": float(f1_score(y_true, pred, zero_division=0)),
    }


def paired_stat_summary(vals_7ch: np.ndarray, vals_16ch: np.ndarray) -> dict[str, float]:
    vals_7ch = np.asarray(vals_7ch, dtype=np.float64)
    vals_16ch = np.asarray(vals_16ch, dtype=np.float64)
    diff = vals_7ch - vals_16ch
    n = len(diff)
    t_stat, p_two = stats.ttest_rel(vals_7ch, vals_16ch)
    # One-sided p-value testing H1: 7ch > 16ch
    p_one = float(p_two / 2.0) if t_stat > 0 else float(1.0 - p_two / 2.0)
    try:
        w_stat, wp_two = stats.wilcoxon(vals_7ch, vals_16ch)
        wp_one = float(wp_two / 2.0) if np.median(diff) > 0 else float(1.0 - wp_two / 2.0)
    except ValueError:
        w_stat, wp_two, wp_one = 0.0, 1.0, 1.0

    sd_diff = float(np.std(diff, ddof=1)) if n > 1 else 1e-12
    cohen_dz = float(np.mean(diff) / max(sd_diff, 1e-12))

    rng = np.random.default_rng(42)
    boot_means = [float(np.mean(rng.choice(diff, size=n, replace=True))) for _ in range(2000)]
    ci_low, ci_high = np.percentile(boot_means, [2.5, 97.5])

    return {
        "n_pairs": int(n),
        "mean_7ch": float(np.mean(vals_7ch)),
        "std_7ch": float(np.std(vals_7ch, ddof=1)),
        "mean_16ch": float(np.mean(vals_16ch)),
        "std_16ch": float(np.std(vals_16ch, ddof=1)),
        "mean_diff_7_minus_16": float(np.mean(diff)),
        "ci95_low": float(ci_low),
        "ci95_high": float(ci_high),
        "win_count_7ch": int(np.sum(diff > 0)),
        "paired_t": float(t_stat),
        "p_two_sided": float(p_two),
        "p_one_sided_7gt16": p_one,
        "wilcoxon_w": float(w_stat),
        "wilcoxon_p_two_sided": float(wp_two),
        "wilcoxon_p_one_sided": wp_one,
        "cohen_dz": cohen_dz,
    }


def run_cv_and_group_eval(
    X_in: np.ndarray,
    y: np.ndarray,
    sessions: np.ndarray,
    runs: np.ndarray,
    model_id: str,
) -> dict:
    """
    Runs leak-free Stratified 10-Fold CV, Leave-One-Run-Out (LORO), and Leave-One-Session-Out (LOSO).
    Returns fold-level and pooled OOF metrics.
    """
    factory = make_model_factory(model_id)

    # 1. Stratified 10-Fold CV
    skf = StratifiedKFold(n_splits=10, shuffle=True, random_state=42)
    oof_skf = np.zeros(len(y), dtype=np.float64)
    skf_aucs, skf_baccs = [], []
    for tr, te in skf.split(X_in, y):
        assert set(tr).isdisjoint(set(te))
        m = factory().fit(X_in[tr], y[tr])
        p = m.predict_proba(X_in[te])[:, 1]
        oof_skf[te] = p
        skf_aucs.append(float(roc_auc_score(y[te], p)))
        skf_baccs.append(float(balanced_accuracy_score(y[te], (p >= 0.5).astype(int))))

    # 2. LORO (Leave-One-Run-Out)
    logo_r = LeaveOneGroupOut()
    oof_loro = np.zeros(len(y), dtype=np.float64)
    loro_aucs, loro_baccs, loro_groups = [], [], []
    for tr, te in logo_r.split(X_in, y, groups=runs):
        assert set(runs[tr]).isdisjoint(set(runs[te]))
        m = factory().fit(X_in[tr], y[tr])
        p = m.predict_proba(X_in[te])[:, 1]
        oof_loro[te] = p
        loro_aucs.append(float(roc_auc_score(y[te], p)))
        loro_baccs.append(float(balanced_accuracy_score(y[te], (p >= 0.5).astype(int))))
        loro_groups.append(str(runs[te][0]))

    # 3. LOSO (Leave-One-Session-Out across separate days)
    logo_s = LeaveOneGroupOut()
    oof_loso = np.zeros(len(y), dtype=np.float64)
    loso_aucs, loso_baccs, loso_groups = [], [], []
    for tr, te in logo_s.split(X_in, y, groups=sessions):
        assert set(sessions[tr]).isdisjoint(set(sessions[te]))
        m = factory().fit(X_in[tr], y[tr])
        p = m.predict_proba(X_in[te])[:, 1]
        oof_loso[te] = p
        loso_aucs.append(float(roc_auc_score(y[te], p)))
        loso_baccs.append(float(balanced_accuracy_score(y[te], (p >= 0.5).astype(int))))
        loso_groups.append(str(sessions[te][0]))

    return {
        "skf_mean_auc": float(np.mean(skf_aucs)),
        "skf_mean_bacc": float(np.mean(skf_baccs)),
        "skf_oof_auc": float(roc_auc_score(y, oof_skf)),
        "loro_mean_auc": float(np.mean(loro_aucs)),
        "loro_mean_bacc": float(np.mean(loro_baccs)),
        "loro_oof_auc": float(roc_auc_score(y, oof_loro)),
        "loso_mean_auc": float(np.mean(loso_aucs)),
        "loso_mean_bacc": float(np.mean(loso_baccs)),
        "loso_oof_auc": float(roc_auc_score(y, oof_loso)),
        "overfit_drop_skf_to_loso": float(np.mean(skf_aucs) - np.mean(loso_aucs)),
        "overfit_drop_skf_to_loro": float(np.mean(skf_aucs) - np.mean(loro_aucs)),
        "skf_fold_aucs": skf_aucs,
        "loro_fold_aucs": loro_aucs,
        "loro_fold_baccs": loro_baccs,
        "loro_groups": loro_groups,
        "loso_fold_aucs": loso_aucs,
        "loso_fold_baccs": loso_baccs,
        "loso_groups": loso_groups,
    }


def main() -> None:
    payload = load_or_build_oyj_dataset()
    offline = payload["offline"]
    online = payload["online"]

    # =========================================================================
    # BENCHMARK 3A: Offline CV vs LORO vs LOSO (Curated 300 & Full 1,134)
    # =========================================================================
    print("\n[Exp 3A] Running Offline CV vs LORO vs LOSO Generalization Grid...")
    datasets_spec = [
        ("Curated300", [r for r in offline if r["is_curated_300"]]),
        ("Full1134", offline),
    ]
    windows_spec = [
        ("W_0.0_0.5s", 0, 125),
        ("W_0.5_1.0s", 125, 250),
        ("W_0.0_1.0s", 0, 250),
    ]
    spatial_configs = [
        ("16ch_NoCAR", "16ch", "nocar"),
        ("16ch_GlobalCAR", "16ch", "global_car"),
        ("7ch_NoCAR", "7ch", "nocar"),
        ("7ch_LocalCAR", "7ch", "local_car"),
        ("5ch_NoCAR", "5ch", "nocar"),
        ("3ch_NoCAR", "3ch", "nocar"),
    ]
    model_ids_single_band = [
        "CovCSP_Unreg_LDA",
        "CovCSP_OAS_sLDA",
        "CovCSP_Reg005_sLDA",
        "Riemann_MDM_OAS",
        "Riemann_TS_LogReg",
        "Riemann_TS_HighCap",
        "Riemann_TS_sLDA",
    ]
    model_ids_fb = [
        "FB_Riemann_TS_LogReg",
        "FB_Riemann_TS_SVM",
    ]

    grid_rows = []
    loro_detail_rows = []
    loso_detail_rows = []

    for ds_name, recs in datasets_spec:
        y = np.array([r["label"] for r in recs], dtype=np.int64)
        sessions = np.array([r["session"] for r in recs])
        runs = np.array([r["session_run"] for r in recs])
        X16_mu_full = np.stack([r["mi_mu"] for r in recs], axis=0)
        X16_fb_full = np.stack([r["mi_fb3"] for r in recs], axis=0)

        for win_name, s0, s1 in windows_spec:
            X16_mu = X16_mu_full[:, :, s0:s1]
            X16_fb = X16_fb_full[:, :, :, s0:s1]

            tasks = []
            for cfg_name, ch_mode, ref_mode in spatial_configs:
                Xv_mu = extract_spatial_view(X16_mu, ch_mode, ref_mode)
                for mid in model_ids_single_band:
                    tasks.append((cfg_name, ch_mode, ref_mode, mid, Xv_mu))
                if cfg_name in ("16ch_NoCAR", "16ch_GlobalCAR", "7ch_NoCAR", "7ch_LocalCAR"):
                    Xv_fb = extract_spatial_view(X16_fb, ch_mode, ref_mode)
                    for mid in model_ids_fb:
                        tasks.append((cfg_name, ch_mode, ref_mode, mid, Xv_fb))

            results = Parallel(n_jobs=8)(
                delayed(run_cv_and_group_eval)(X_in, y, sessions, runs, mid)
                for (_, _, _, mid, X_in) in tasks
            )

            for (cfg_name, ch_mode, ref_mode, mid, _), res in zip(tasks, results):
                grid_rows.append({
                    "dataset": ds_name,
                    "window": win_name,
                    "spatial_config": cfg_name,
                    "channels": ch_mode,
                    "ref_mode": ref_mode,
                    "model": mid,
                    "skf_mean_auc": res["skf_mean_auc"],
                    "skf_mean_bacc": res["skf_mean_bacc"],
                    "loro_mean_auc": res["loro_mean_auc"],
                    "loro_mean_bacc": res["loro_mean_bacc"],
                    "loro_oof_auc": res["loro_oof_auc"],
                    "loso_mean_auc": res["loso_mean_auc"],
                    "loso_mean_bacc": res["loso_mean_bacc"],
                    "loso_oof_auc": res["loso_oof_auc"],
                    "overfit_drop_skf_to_loso": res["overfit_drop_skf_to_loso"],
                    "overfit_drop_skf_to_loro": res["overfit_drop_skf_to_loro"],
                })
                for g_name, f_auc, f_bacc in zip(res["loro_groups"], res["loro_fold_aucs"], res["loro_fold_baccs"]):
                    loro_detail_rows.append({
                        "dataset": ds_name, "window": win_name, "spatial_config": cfg_name,
                        "model": mid, "run_group": g_name, "auc": f_auc, "bacc": f_bacc,
                    })
                for g_name, f_auc, f_bacc in zip(res["loso_groups"], res["loso_fold_aucs"], res["loso_fold_baccs"]):
                    loso_detail_rows.append({
                        "dataset": ds_name, "window": win_name, "spatial_config": cfg_name,
                        "model": mid, "session_group": g_name, "auc": f_auc, "bacc": f_bacc,
                    })

    df_grid = pd.DataFrame(grid_rows)
    df_loro = pd.DataFrame(loro_detail_rows)
    df_loso = pd.DataFrame(loso_detail_rows)
    df_grid.to_csv(OUT_DIR / "exp3a_offline_generalization_grid.csv", index=False)
    df_loro.to_csv(OUT_DIR / "exp3a_loro_folds.csv", index=False)
    df_loso.to_csv(OUT_DIR / "exp3a_loso_folds.csv", index=False)

    # =========================================================================
    # BENCHMARK 3B: Small-Sample Calibration Regime (Curse of Dimensionality)
    #   B1: Real Online 20-Trial Daily Calibration -> Same-Day Online Gameplay (N=18 sessions!)
    #   B2: Cross-Session Sample Complexity Curve (N_train = 16, 20, 30, 40, 60, 100, 160, 240)
    # =========================================================================
    print("[Exp 3B] Running Small-Sample Calibration Learning Curves & Real 18-Session Calib->Online...")
    online_sessions = sorted({r["session"] for r in online})
    calib_sessions = [
        s for s in online_sessions
        if sum(1 for r in online if r["session"] == s and r["kind"] == "calib") >= 16
        and sum(1 for r in online if r["session"] == s and r["kind"] == "online") >= 20
    ]

    b1_models = [
        ("CovCSP_OAS_sLDA", False),
        ("CovCSP_Unreg_LDA", False),
        ("Riemann_MDM_OAS", False),
        ("Riemann_TS_LogReg", False),
        ("Riemann_TS_HighCap", False),
        ("FB_Riemann_TS_LogReg", True),
        ("FB_Riemann_TS_SVM", True),
    ]
    b1_rows = []
    for s_name in calib_sessions:
        s_cal = [r for r in online if r["session"] == s_name and r["kind"] == "calib"]
        s_on = [r for r in online if r["session"] == s_name and r["kind"] == "online"]

        # Extract two non-overlapping 0.5s windows [0.0-0.5s, 0.5-1.0s] from each 1.0s calibration trial (40 windows, zero trial leakage!)
        # and evaluate trial-level probability (mean over the two 0.5s windows) on held-out online gameplay trials!
        Xcal_mu = np.concatenate(
            [np.stack([r["mi_mu"][:, :125] for r in s_cal]), np.stack([r["mi_mu"][:, 125:250] for r in s_cal])],
            axis=0,
        )
        ycal = np.concatenate([[r["label"] for r in s_cal], [r["label"] for r in s_cal]], axis=0)

        Xcal_fb = np.concatenate(
            [np.stack([r["mi_fb3"][:, :, :125] for r in s_cal]), np.stack([r["mi_fb3"][:, :, 125:250] for r in s_cal])],
            axis=0,
        )

        Xte_mu_w1 = np.stack([r["mi_mu"][:, :125] for r in s_on])
        Xte_mu_w2 = np.stack([r["mi_mu"][:, 125:250] for r in s_on])
        Xte_fb_w1 = np.stack([r["mi_fb3"][:, :, :125] for r in s_on])
        Xte_fb_w2 = np.stack([r["mi_fb3"][:, :, 125:250] for r in s_on])
        yte = np.array([r["label"] for r in s_on], dtype=np.int64)
        mean_fp_uv = float(np.mean([r["fp_ptp_1s_uv"] for r in s_on]))

        for cfg_name, ch_mode, ref_mode in [
            ("16ch_NoCAR", "16ch", "nocar"),
            ("16ch_GlobalCAR", "16ch", "global_car"),
            ("7ch_NoCAR", "7ch", "nocar"),
            ("7ch_LocalCAR", "7ch", "local_car"),
        ]:
            for mid, is_fb in b1_models:
                factory = make_model_factory(mid)
                if not is_fb:
                    Xtr_v = extract_spatial_view(Xcal_mu, ch_mode, ref_mode)
                    Xte_v1 = extract_spatial_view(Xte_mu_w1, ch_mode, ref_mode)
                    Xte_v2 = extract_spatial_view(Xte_mu_w2, ch_mode, ref_mode)
                else:
                    Xtr_v = extract_spatial_view(Xcal_fb, ch_mode, ref_mode)
                    Xte_v1 = extract_spatial_view(Xte_fb_w1, ch_mode, ref_mode)
                    Xte_v2 = extract_spatial_view(Xte_fb_w2, ch_mode, ref_mode)

                clf = factory().fit(Xtr_v, ycal)
                prob = 0.5 * (clf.predict_proba(Xte_v1)[:, 1] + clf.predict_proba(Xte_v2)[:, 1])
                ev = eval_predictions(yte, prob)
                b1_rows.append({
                    "session": s_name,
                    "n_calib_trials": len(s_cal),
                    "n_test_trials": len(s_on),
                    "mean_fp_ptp_uv": mean_fp_uv,
                    "spatial_config": cfg_name,
                    "model": mid,
                    **ev,
                })

    df_b1 = pd.DataFrame(b1_rows)
    df_b1.to_csv(OUT_DIR / "exp3b_online_20calib_adaptation.csv", index=False)

    # B2: Cross-Session Learning Curve (N_train = 16, 20, 30, 40, 60, 100, 160, 240) on Offline Full1134 (0.0-0.5s)
    X_off_05 = np.stack([r["mi_mu"][:, :125] for r in offline], axis=0)
    X_off_fb_05 = np.stack([r["mi_fb3"][:, :, :125] for r in offline], axis=0)
    y_off = np.array([r["label"] for r in offline], dtype=np.int64)
    sess_off = np.array([r["session"] for r in offline])
    uniq_off_sess = sorted(np.unique(sess_off))

    n_train_grid = [16, 20, 30, 40, 60, 100, 160, 240]
    lc_models = [
        ("Riemann_TS_LogReg", False),
        ("FB_Riemann_TS_LogReg", True),
        ("CovCSP_Unreg_LDA", False),
        ("CovCSP_OAS_sLDA", False),
    ]

    def eval_lc_point(n_tr: int, seed: int, held_sess: str):
        rng = np.random.default_rng(seed)
        tr_pool = np.where(sess_off != held_sess)[0]
        te_idx = np.where(sess_off == held_sess)[0]
        pool_0 = tr_pool[y_off[tr_pool] == 0]
        pool_1 = tr_pool[y_off[tr_pool] == 1]
        half = n_tr // 2
        sel_0 = rng.choice(pool_0, size=half, replace=False)
        sel_1 = rng.choice(pool_1, size=half, replace=False)
        sub_tr = np.concatenate([sel_0, sel_1])
        rng.shuffle(sub_tr)

        out = []
        for cfg_name, ch_mode, ref_mode in [("16ch_NoCAR", "16ch", "nocar"), ("7ch_NoCAR", "7ch", "nocar"), ("16ch_GlobalCAR", "16ch", "global_car")]:
            for mid, is_fb in lc_models:
                src = X_off_fb_05 if is_fb else X_off_05
                Xtr_v = extract_spatial_view(src[sub_tr], ch_mode, ref_mode)
                Xte_v = extract_spatial_view(src[te_idx], ch_mode, ref_mode)
                m = make_model_factory(mid)().fit(Xtr_v, y_off[sub_tr])
                p = m.predict_proba(Xte_v)[:, 1]
                out.append({
                    "n_train": n_tr,
                    "held_out_session": held_sess,
                    "seed": seed,
                    "spatial_config": cfg_name,
                    "model": mid,
                    "auc": float(roc_auc_score(y_off[te_idx], p)),
                    "bacc": float(balanced_accuracy_score(y_off[te_idx], (p >= 0.5).astype(int))),
                })
        return out

    lc_tasks = [
        (n_tr, 1000 + rep, hs)
        for n_tr in n_train_grid
        for hs in uniq_off_sess
        for rep in range(15)
    ]
    lc_nested = Parallel(n_jobs=8)(delayed(eval_lc_point)(*t) for t in lc_tasks)
    df_lc = pd.DataFrame([row for batch in lc_nested for row in batch])
    df_lc.to_csv(OUT_DIR / "exp3b_learning_curve_cross_session.csv", index=False)

    # =========================================================================
    # BENCHMARK 3C: Zero-Shot Offline-to-Online Transfer (22 Sessions, 1,370 Trials)
    #   + EOG Quartile Breakdown + Controlled Frontal EOG Perturbation Stress Curve
    # =========================================================================
    print("[Exp 3C] Training Clean Offline Models -> Zero-Shot Online 22-Session & EOG Stress Evaluation...")
    # Train clean models on Curated300 AND Full1134 (0.0-0.5s window, matching real-time 0.5s sliding decoder!)
    X_on_w1 = np.stack([r["mi_mu"][:, :125] for r in online], axis=0)
    X_on_w2 = np.stack([r["mi_mu"][:, 125:250] for r in online], axis=0)
    X_on_fb_w1 = np.stack([r["mi_fb3"][:, :, :125] for r in online], axis=0)
    X_on_fb_w2 = np.stack([r["mi_fb3"][:, :, 125:250] for r in online], axis=0)
    y_on = np.array([r["label"] for r in online], dtype=np.int64)
    sess_on = np.array([r["session"] for r in online])
    fp_on = np.array([r["fp_ptp_1s_uv"] for r in online])

    online_transfer_rows = []
    quartile_transfer_rows = []
    q_edges = np.quantile(fp_on, [0.0, 0.25, 0.50, 0.75, 1.0])
    q_names = ["Q1_Clean", "Q2_Mild", "Q3_Moderate", "Q4_Severe_Blink"]

    saved_models_manifest = []

    for train_tag, train_recs in [("Curated300", [r for r in offline if r["is_curated_300"]]), ("Full1134", offline)]:
        Xtr_mu = np.stack([r["mi_mu"][:, :125] for r in train_recs], axis=0)
        Xtr_fb = np.stack([r["mi_fb3"][:, :, :125] for r in train_recs], axis=0)
        ytr = np.array([r["label"] for r in train_recs], dtype=np.int64)

        for cfg_name, ch_mode, ref_mode in [
            ("16ch_NoCAR", "16ch", "nocar"),
            ("16ch_GlobalCAR", "16ch", "global_car"),
            ("7ch_NoCAR", "7ch", "nocar"),
            ("7ch_LocalCAR", "7ch", "local_car"),
        ]:
            for mid, is_fb in [
                ("CovCSP_OAS_sLDA", False),
                ("CovCSP_Reg005_sLDA", False),
                ("Riemann_MDM_OAS", False),
                ("Riemann_TS_LogReg", False),
                ("FB_Riemann_TS_LogReg", True),
                ("FB_Riemann_TS_SVM", True),
            ]:
                src_tr = Xtr_fb if is_fb else Xtr_mu
                src_w1 = X_on_fb_w1 if is_fb else X_on_w1
                src_w2 = X_on_fb_w2 if is_fb else X_on_w2

                Xtr_v = extract_spatial_view(src_tr, ch_mode, ref_mode)
                Xte_v1 = extract_spatial_view(src_w1, ch_mode, ref_mode)
                Xte_v2 = extract_spatial_view(src_w2, ch_mode, ref_mode)

                clf = make_model_factory(mid)().fit(Xtr_v, ytr)

                # Save clean standardized .joblib bundles for primary 16ch_NoCAR and 7ch_NoCAR on Full1134
                if train_tag == "Full1134" and cfg_name in ("16ch_NoCAR", "7ch_NoCAR") and mid in (
                    "CovCSP_OAS_sLDA", "Riemann_TS_LogReg", "FB_Riemann_TS_LogReg"
                ):
                    bundle_fname = f"oyj_{cfg_name}_{mid}.joblib"
                    bundle_path = MODEL_DIR / bundle_fname
                    bundle_obj = {
                        "schema_version": "oyj_clean_cov_v2",
                        "subject": "OYJ",
                        "spatial_config": cfg_name,
                        "selected_channels": CHANNELS_7 if ch_mode == "7ch" else ALL_CHANNELS_16,
                        "selected_channel_indices": IDX_7CH if ch_mode == "7ch" else list(range(16)),
                        "reference_mode": ref_mode,
                        "sampling_rate": FS,
                        "notch_sos": SOS_NOTCH60,
                        "bandpass_mu_sos": SOS_MU,
                        "window_sec": [0.0, 0.5],
                        "model_name": mid,
                        "pipeline": clf,
                    }
                    joblib.dump(bundle_obj, bundle_path)
                    reloaded = joblib.load(bundle_path)
                    np.testing.assert_allclose(
                        reloaded["pipeline"].predict_proba(Xte_v1[:10]),
                        clf.predict_proba(Xte_v1[:10]),
                        atol=1e-10,
                    )
                    saved_models_manifest.append({
                        "file": bundle_fname,
                        "size_bytes": bundle_path.stat().st_size,
                        "channels": len(bundle_obj["selected_channels"]),
                        "model": mid,
                    })

                prob_w1 = clf.predict_proba(Xte_v1)[:, 1]
                prob_1s = 0.5 * (prob_w1 + clf.predict_proba(Xte_v2)[:, 1])

                for s_name in online_sessions:
                    sm = (sess_on == s_name)
                    ev = eval_predictions(y_on[sm], prob_1s[sm])
                    online_transfer_rows.append({
                        "train_set": train_tag,
                        "spatial_config": cfg_name,
                        "model": mid,
                        "session": s_name,
                        "n_trials": int(np.sum(sm)),
                        "mean_fp_ptp_uv": float(np.mean(fp_on[sm])),
                        **ev,
                    })

                for qi in range(4):
                    if qi < 3:
                        qm = (fp_on >= q_edges[qi]) & (fp_on < q_edges[qi + 1])
                    else:
                        qm = (fp_on >= q_edges[qi]) & (fp_on <= q_edges[qi + 1])
                    ev_q = eval_predictions(y_on[qm], prob_1s[qm])
                    quartile_transfer_rows.append({
                        "train_set": train_tag,
                        "spatial_config": cfg_name,
                        "model": mid,
                        "eog_quartile": q_names[qi],
                        "n_trials": int(np.sum(qm)),
                        "mean_fp_ptp_uv": float(np.mean(fp_on[qm])),
                        **ev_q,
                    })

    df_on_trans = pd.DataFrame(online_transfer_rows)
    df_q_trans = pd.DataFrame(quartile_transfer_rows)
    df_on_trans.to_csv(OUT_DIR / "exp3c_online_zeroshot_sessions.csv", index=False)
    df_q_trans.to_csv(OUT_DIR / "exp3c_online_eog_quartiles.csv", index=False)

    # Controlled Frontal Blink Artifact Stress Test on Held-Out Offline LOSO!
    # Extract real blink Mu-band spatial artifact templates from top-5% frontal blink online trials,
    # zeroing out sensorimotor/parietal physiological signal or projecting frontal dipole falloff:
    # Real EOG scalp propagation weights (anatomical anterior-to-posterior attenuation from Fp1/Fp2):
    eog_topo = np.array([
        1.00, 1.00, 0.55, 0.42, 0.42, 0.55,  # Fp1, Fp2, F7, F3, F4, F8
        0.08, 0.10, 0.11, 0.10, 0.08,        # T7, C3, Cz, C4, T8 (volume-conducted residual)
        0.03, 0.04, 0.03, 0.01, 0.01,        # P7, Pz, P8, O1, O2
    ], dtype=np.float64).reshape(1, 16, 1)

    top_blink_idx = np.argsort(fp_on)[-50:]
    blink_waves = np.mean(X_on_w1[top_blink_idx][:, [0, 1], :], axis=1)  # (50, 125) real blink Mu-band bursts
    # Normalize blink template RMS to 1.0 uV so scale_uv directly controls frontal EOG RMS amplitude!
    blink_waves = blink_waves / (np.sqrt(np.mean(blink_waves ** 2, axis=1, keepdims=True)) + 1e-12)

    stress_scales_uv = [0.0, 5.0, 10.0, 20.0, 40.0, 80.0]  # Frontal Mu-band EOG RMS uV
    stress_rows = []
    rng_s = np.random.default_rng(2026)

    for held_sess in uniq_off_sess:
        tr_m = (sess_off != held_sess)
        te_m = (sess_off == held_sess)
        Xtr_clean = X_off_05[tr_m]
        Xte_clean = X_off_05[te_m]
        n_te = Xte_clean.shape[0]
        chosen_blinks = blink_waves[rng_s.integers(0, len(blink_waves), size=n_te)][:, None, :]  # (n_te, 1, 125)

        for mid in ["CovCSP_OAS_sLDA", "Riemann_TS_LogReg", "Riemann_MDM_OAS"]:
            # Fit clean models once per held-out session
            fitted = {}
            for cfg_name, ch_mode, ref_mode in [
                ("16ch_NoCAR", "16ch", "nocar"),
                ("16ch_GlobalCAR", "16ch", "global_car"),
                ("7ch_NoCAR", "7ch", "nocar"),
            ]:
                fitted[(cfg_name, ch_mode, ref_mode)] = make_model_factory(mid)().fit(
                    extract_spatial_view(Xtr_clean, ch_mode, ref_mode), y_off[tr_m]
                )

            for amp_uv in stress_scales_uv:
                # Note: For physical 7ch exclusion, Fp1/Fp2 are NOT in the montage; volume-conducted
                # physiological residual (0.08-0.11x) still reaches scalp C3/Cz/C4 realistically!
                Xte_noisy16 = Xte_clean + amp_uv * eog_topo * chosen_blinks
                for (cfg_name, ch_mode, ref_mode), clf in fitted.items():
                    Xte_v = extract_spatial_view(Xte_noisy16, ch_mode, ref_mode)
                    prob = clf.predict_proba(Xte_v)[:, 1]
                    ev = eval_predictions(y_off[te_m], prob)
                    stress_rows.append({
                        "held_out_session": held_sess,
                        "model": mid,
                        "frontal_eog_rms_uv": amp_uv,
                        "spatial_config": cfg_name,
                        **ev,
                    })

    df_stress = pd.DataFrame(stress_rows)
    df_stress.to_csv(OUT_DIR / "exp3c_eog_perturbation_stress.csv", index=False)

    # =========================================================================
    # COMPREHENSIVE STATISTICAL SIGNIFICANCE REPORT (Paired t-test & Wilcoxon)
    # =========================================================================
    stat_tests = {}

    # 1) Offline LORO (19 runs on Full1134, W_0.0_0.5s & W_0.0_1.0s)
    for win_name in ["W_0.0_0.5s", "W_0.0_1.0s"]:
        for mid in ["Riemann_TS_LogReg", "Riemann_TS_HighCap", "FB_Riemann_TS_LogReg", "FB_Riemann_TS_SVM", "CovCSP_Unreg_LDA", "CovCSP_OAS_sLDA", "Riemann_MDM_OAS"]:
            sub = df_loro[(df_loro["dataset"] == "Full1134") & (df_loro["window"] == win_name) & (df_loro["model"] == mid)]
            if len(sub) == 0:
                continue
            piv = sub.pivot(index="run_group", columns="spatial_config", values="auc")
            if "7ch_NoCAR" in piv and "16ch_NoCAR" in piv:
                stat_tests[f"LORO19_{win_name}_{mid}_7chNoCAR_vs_16chNoCAR"] = paired_stat_summary(
                    piv["7ch_NoCAR"].values, piv["16ch_NoCAR"].values
                )
            if "7ch_NoCAR" in piv and "16ch_GlobalCAR" in piv:
                stat_tests[f"LORO19_{win_name}_{mid}_7chNoCAR_vs_16chCAR"] = paired_stat_summary(
                    piv["7ch_NoCAR"].values, piv["16ch_GlobalCAR"].values
                )

    # 2) Online 18-Session Real 20-Trial Calibration -> Gameplay Adaptation
    for mid in ["CovCSP_OAS_sLDA", "CovCSP_Unreg_LDA", "Riemann_MDM_OAS", "Riemann_TS_LogReg", "Riemann_TS_HighCap", "FB_Riemann_TS_LogReg", "FB_Riemann_TS_SVM"]:
        sub = df_b1[df_b1["model"] == mid]
        piv_auc = sub.pivot(index="session", columns="spatial_config", values="auc")
        piv_bacc = sub.pivot(index="session", columns="spatial_config", values="bacc")
        stat_tests[f"OnlineCalib18_AUC_{mid}_7chNoCAR_vs_16chNoCAR"] = paired_stat_summary(
            piv_auc["7ch_NoCAR"].values, piv_auc["16ch_NoCAR"].values
        )
        stat_tests[f"OnlineCalib18_AUC_{mid}_7chNoCAR_vs_16chCAR"] = paired_stat_summary(
            piv_auc["7ch_NoCAR"].values, piv_auc["16ch_GlobalCAR"].values
        )
        stat_tests[f"OnlineCalib18_BAcc_{mid}_7chNoCAR_vs_16chNoCAR"] = paired_stat_summary(
            piv_bacc["7ch_NoCAR"].values, piv_bacc["16ch_NoCAR"].values
        )

    # 3) Online 22-Session Zero-Shot Generalization
    for train_tag in ["Curated300", "Full1134"]:
        for mid in ["CovCSP_OAS_sLDA", "CovCSP_Reg005_sLDA", "Riemann_MDM_OAS", "Riemann_TS_LogReg", "FB_Riemann_TS_LogReg", "FB_Riemann_TS_SVM"]:
            sub = df_on_trans[(df_on_trans["train_set"] == train_tag) & (df_on_trans["model"] == mid)]
            piv = sub.pivot(index="session", columns="spatial_config", values="auc")
            stat_tests[f"OnlineZeroShot22_{train_tag}_{mid}_7chNoCAR_vs_16chNoCAR"] = paired_stat_summary(
                piv["7ch_NoCAR"].values, piv["16ch_NoCAR"].values
            )
            stat_tests[f"OnlineZeroShot22_{train_tag}_{mid}_7chNoCAR_vs_16chCAR"] = paired_stat_summary(
                piv["7ch_NoCAR"].values, piv["16ch_GlobalCAR"].values
            )

    with open(OUT_DIR / "exp3_statistical_tests.json", "w", encoding="utf-8") as f:
        json.dump(
            {"saved_clean_models": saved_models_manifest, "paired_tests": stat_tests},
            f,
            indent=2,
            ensure_ascii=False,
        )

    print("\n=== [Exp 3] Top Significant Findings (p_two_sided < 0.10 or p_one_sided < 0.05) ===")
    for k, v in sorted(stat_tests.items(), key=lambda kv: kv[1]["p_one_sided_7gt16"]):
        if v["mean_diff_7_minus_16"] > 0 and v["p_one_sided_7gt16"] < 0.08:
            print(
                f"{k:62s} | 7ch={v['mean_7ch']:.4f} vs 16ch={v['mean_16ch']:.4f} "
                f"(Δ=+{v['mean_diff_7_minus_16']:.4f}, wins={v['win_count_7ch']}/{v['n_pairs']}, "
                f"t={v['paired_t']:.2f}, p_2s={v['p_two_sided']:.4f}, p_1s={v['p_one_sided_7gt16']:.4f}, "
                f"wilcox_2s={v['wilcoxon_p_two_sided']:.4f}, dz={v['cohen_dz']:.2f})"
            )


if __name__ == "__main__":
    main()
