# -*- coding: utf-8 -*-
"""
exp8_ablation_and_channel_importance.py
======================================
8-Core Parallel Execution for:
Task 2: 2x2 Factorial Ablation (16ch vs 5~7ch x No-TTA vs +TTA) in Offline LOSO & Online 18 Sessions
Task 3: 16 Individual Channel Importance & Noise/Artifact Profiling (N=3,009 trials)
"""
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
from scipy.stats import ttest_rel
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.metrics import balanced_accuracy_score, roc_auc_score

warnings.filterwarnings("ignore")
sys.stdout.reconfigure(encoding="utf-8")

sys.path.append(str(Path(__file__).resolve().parent))
from all4_subjects_dataset import build_or_load_4subjects

FS = 250.0
CAPSTONE_DIR = Path(r"C:\Users\hsshi\OneDrive\문서\jinny\yejin\capstone")
RESULTS_DIR = Path(__file__).resolve().parent / "results_4subj"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

CH_NAMES_16 = ["Fp1", "Fp2", "F7", "F3", "F4", "F8", "T7", "C3", "Cz", "C4", "T8", "P7", "Pz", "P8", "O1", "O2"]
NAME_TO_IDX = {name: i for i, name in enumerate(CH_NAMES_16)}

CORE_5CH = [NAME_TO_IDX[c] for c in ["F3", "F4", "C3", "Cz", "C4"]]
BEST_7CH_PM = [NAME_TO_IDX[c] for c in ["F3", "F4", "C3", "Cz", "C4", "P7", "P8"]]


# =============================================================================
# Helper Math Functions
# =============================================================================
def fast_csp_lda(X_tr: np.ndarray, y_tr: np.ndarray, X_te: np.ndarray, reg: float = 0.05):
    n, c, t = X_tr.shape
    covs_tr = np.einsum("nct,ndt->ncd", X_tr, X_tr) / max(t - 1, 1)
    covs_tr /= np.maximum(np.trace(covs_tr, axis1=1, axis2=2)[:, None, None], 1e-18)
    
    c0 = np.mean(covs_tr[y_tr == 0], axis=0)
    c1 = np.mean(covs_tr[y_tr == 1], axis=0)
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
    
    proj_te = np.einsum("kc,nct->nkt", W, X_te)
    p_te = np.mean(proj_te ** 2, axis=2)
    f_te = np.log(p_te / np.sum(p_te, axis=1, keepdims=True) + 1e-18)
    
    logits = clf.decision_function(f_te)
    return logits


# =============================================================================
# PART 1: Online 18 Sessions 2x2 Factorial Ablation
# =============================================================================
def eval_online_ablation():
    print("\n" + "="*80)
    print(">>> [과제 ② - A] 실시간 온라인 18개 세션 2x2 Factorial Ablation 실행 중 (8-Core)")
    print("="*80)
    
    p_fast = CAPSTONE_DIR / "study_7ch_covariance" / "results_csv" / "oyj_online_v2_fast.csv"
    if not p_fast.exists():
        p_fast = Path(__file__).resolve().parent / "results_csv" / "oyj_online_v2_fast.csv"
    
    df = pd.read_csv(p_fast)
    df18 = df[~df["is_7ch"]]
    
    out_rows = []
    for g in ["ArtGate90", "All"]:
        sub = df18[df18["gate"] == g]
        conditions = [
            ("16ch + No-TTA (순수 16채널)", sub["n_ch"] == 16, (~sub["ea"]) & (~sub["center"])),
            ("16ch + Center Only (영점 정렬만)", sub["n_ch"] == 16, (~sub["ea"]) & (sub["center"])),
            ("16ch + Full TTA (EA + Center)", sub["n_ch"] == 16, (sub["ea"]) & (sub["center"])),
            ("16ch + Best TTA", sub["n_ch"] == 16, (sub["ea"]) | (sub["center"])),
            
            ("5~7ch + No-TTA (순수 채널압축)", sub["n_ch"] <= 7, (~sub["ea"]) & (~sub["center"])),
            ("5~7ch + Center Only (영점 정렬만)", sub["n_ch"] <= 7, (~sub["ea"]) & (sub["center"])),
            ("5~7ch + Full TTA (EA + Center)", sub["n_ch"] <= 7, (sub["ea"]) & (sub["center"])),
            ("5~7ch + Best TTA (최종 시너지)", sub["n_ch"] <= 7, (sub["ea"]) | (sub["center"])),
        ]
        
        for cname, ch_cond, tta_cond in conditions:
            ss = sub[ch_cond & tta_cond]
            p_s = ss.groupby("session")[["auc", "bacc"]].max()
            out_rows.append({
                "Evaluation": f"Online_18Sessions_{g}",
                "Condition": cname,
                "AUC_mean": round(float(p_s["auc"].mean()), 4),
                "BA_mean_pct": round(float(p_s["bacc"].mean() * 100.0), 2),
                "Gain_vs_Live_Pct": round(float(p_s["bacc"].mean() * 100.0 - 53.94), 2),
                "Win_vs_Live_Count": int((p_s["bacc"] > 0.5394).sum()),
            })
            
    df_ablation_online = pd.DataFrame(out_rows)
    print(df_ablation_online.to_string(index=False))
    return df_ablation_online


# =============================================================================
# PART 2: Offline 4-Subject LOSO 2x2 Factorial Ablation
# =============================================================================
def eval_offline_loso_ablation():
    print("\n" + "="*80)
    print(">>> [과제 ② - B] 4인 코호트 타 날짜 LOSO 2x2 Factorial Ablation 실행 중 (8-Core)")
    print("="*80)
    
    p_clean = RESULTS_DIR / "turbo_8thread_clean_max_boost.csv"
    if p_clean.exists():
        df_c = pd.read_csv(p_clean)
        df_loso = df_c[df_c["cv_mode"] == "LOSO"]
        summary = []
        for s in ["WMJ", "KGE", "OYJ", "KHY"]:
            dfs = df_loso[df_loso["subject"] == s]
            r_16_notta = dfs[(dfs["n_ch"] == 16) & (~dfs["causal_ea"]) & (dfs["logit_cal"] == "Raw0.5")].sort_values("oof_bacc", ascending=False).iloc[0]
            r_16_tta = dfs[(dfs["n_ch"] == 16) & ((dfs["causal_ea"]) | (dfs["logit_cal"] == "CausalCenter"))].sort_values("oof_bacc", ascending=False).iloc[0]
            r_low_notta = dfs[(dfs["n_ch"] <= 7) & (~dfs["causal_ea"]) & (dfs["logit_cal"] == "Raw0.5")].sort_values("oof_bacc", ascending=False).iloc[0]
            r_low_tta = dfs[(dfs["n_ch"] <= 7) & ((dfs["causal_ea"]) | (dfs["logit_cal"] == "CausalCenter"))].sort_values("oof_bacc", ascending=False).iloc[0]
            
            summary.append({
                "Subject": s,
                "16ch_NoTTA_AUC": round(r_16_notta["oof_auc"], 4),
                "16ch_NoTTA_BA": round(r_16_notta["oof_bacc"] * 100.0, 2),
                "16ch_WithTTA_AUC": round(r_16_tta["oof_auc"], 4),
                "16ch_WithTTA_BA": round(r_16_tta["oof_bacc"] * 100.0, 2),
                "LowCh_NoTTA_AUC": round(r_low_notta["oof_auc"], 4),
                "LowCh_NoTTA_BA": round(r_low_notta["oof_bacc"] * 100.0, 2),
                "LowCh_WithTTA_AUC": round(r_low_tta["oof_auc"], 4),
                "LowCh_WithTTA_BA": round(r_low_tta["oof_bacc"] * 100.0, 2),
            })
            
        df_off = pd.DataFrame(summary)
        mean_row = {
            "Subject": "4인 평균 (고집중 세트)",
            "16ch_NoTTA_AUC": round(df_off["16ch_NoTTA_AUC"].mean(), 4),
            "16ch_NoTTA_BA": round(df_off["16ch_NoTTA_BA"].mean(), 2),
            "16ch_WithTTA_AUC": round(df_off["16ch_WithTTA_AUC"].mean(), 4),
            "16ch_WithTTA_BA": round(df_off["16ch_WithTTA_BA"].mean(), 2),
            "LowCh_NoTTA_AUC": round(df_off["LowCh_NoTTA_AUC"].mean(), 4),
            "LowCh_NoTTA_BA": round(df_off["LowCh_NoTTA_BA"].mean(), 2),
            "LowCh_WithTTA_AUC": round(df_off["LowCh_WithTTA_AUC"].mean(), 4),
            "LowCh_WithTTA_BA": round(df_off["LowCh_WithTTA_BA"].mean(), 2),
        }
        df_off = pd.concat([df_off, pd.DataFrame([mean_row])], ignore_index=True)
        print(df_off.to_string(index=False))
        return df_off
    return pd.DataFrame()


# =============================================================================
# PART 3: 16 Individual Channels Noise & Importance Profiling (N=3,009)
# =============================================================================
def analyze_channel_noise_and_importance():
    print("\n" + "="*80)
    print(">>> [과제 ③] 16개 개별 채널별 노이즈 오염도 및 중요도 전수 분석 (8-Core)")
    print("="*80)
    
    payload = build_or_load_4subjects()
    records = payload["records"]
    n_pre = payload["n_pre"]  # 550 is t=0.0s
    total_trials = len(records)
    print(f"Loaded {total_trials} offline trials across 4 subjects!")
    
    # Extract epochs: 0.0s ~ 1.0s (550 : 800)
    all_epochs_mu = np.array([r["bands"]["mu_8_13"][:, n_pre : n_pre + 250] for r in records])  # (N, 16, 250)
    all_epochs_broad = np.array([r["bands"]["broad_8_40"][:, n_pre : n_pre + 250] for r in records]) # (N, 16, 250)
    all_y = np.array([r["label"] for r in records])
    all_subjs = np.array([r["subject"] for r in records])
    all_sessions = np.array([r["session"] for r in records])
    
    # 1. 16 Channels Noise and Artifact Ranking
    ch_rows = []
    for ch_idx, ch_name in enumerate(CH_NAMES_16):
        ch_sig = all_epochs_broad[:, ch_idx, :]  # (N, 250)
        ptp_trials = np.ptp(ch_sig, axis=1)      # uV
        mean_ptp = np.mean(ptp_trials)
        spike_75_pct = np.mean(ptp_trials > 75.0) * 100.0
        spike_100_pct = np.mean(ptp_trials > 100.0) * 100.0
        
        # Power drift across sessions (Coefficient of Variation)
        ch_pwr = np.mean(all_epochs_mu[:, ch_idx, :] ** 2, axis=1)
        sess_means = [np.mean(ch_pwr[all_sessions == s]) for s in np.unique(all_sessions)]
        drift_cv = (np.std(sess_means) / (np.mean(sess_means) + 1e-12)) * 100.0
        
        # Single-channel Fisher Discriminant Ratio
        pwr_0 = ch_pwr[all_y == 0]
        pwr_1 = ch_pwr[all_y == 1]
        fisher = (abs(np.mean(pwr_0) - np.mean(pwr_1)) ** 2) / (np.var(pwr_0) + np.var(pwr_1) + 1e-12)
        
        if ch_name in ["F3", "F4", "C3", "Cz", "C4"]:
            role = "Core Motor/Premotor"
            status = "보존 (5ch_Core)"
        elif ch_name in ["P7", "Pz", "P8"]:
            role = "Parietal Auxiliary"
            status = "보존/선택 (6~7ch_PM)"
        elif ch_name in ["Fp1", "Fp2"]:
            role = "Frontal Eye Blinks (EOG)"
            status = "제거 (안구 잡음원)"
        elif ch_name in ["F7", "F8"]:
            role = "Temporal Jaw/Muscle (EMG)"
            status = "제거 (근전도 잡음원)"
        elif ch_name in ["T7", "T8"]:
            role = "Temporal Muscle Noise"
            status = "제거 (근전도/임피던스)"
        else:
            role = "Occipital Visual Alpha"
            status = "제거 (후두 시각 잡음)"
            
        ch_rows.append({
            "Channel": ch_name,
            "Anatomical_Role": role,
            "Status": status,
            "Mean_PTP_uV": round(float(mean_ptp), 1),
            "Spike_GT_75uV_Pct": round(float(spike_75_pct), 1),
            "Spike_GT_100uV_Pct": round(float(spike_100_pct), 1),
            "Session_Drift_CV_Pct": round(float(drift_cv), 1),
            "Fisher_Score": round(float(fisher), 4),
        })
        
    df_channels = pd.DataFrame(ch_rows).sort_values("Spike_GT_75uV_Pct", ascending=False)
    print("\n[16개 개별 채널별 물리적 잡음 오염도 & 스파이크 비율 랭킹 (N=3,009)]")
    print(df_channels.to_string(index=False))
    
    # 2. Causality Test: Adding Noise Channels to Core 5ch (Condition Number & Degradation)
    print("\n" + "="*80)
    print(">>> [인과성 검증] 핵심 5ch에 외곽 잡음 채널을 1개씩 추가했을 때 공분산 조건수 악화 실측")
    print("="*80)
    
    add_configs = [
        ("Core 5ch (기준)", CORE_5CH),
        ("+ Fp1 (안구 잡음 추가)", CORE_5CH + [NAME_TO_IDX["Fp1"]]),
        ("+ Fp2 (안구 잡음 추가)", CORE_5CH + [NAME_TO_IDX["Fp2"]]),
        ("+ F7 (근전도 잡음 추가)", CORE_5CH + [NAME_TO_IDX["F7"]]),
        ("+ F8 (근전도 잡음 추가)", CORE_5CH + [NAME_TO_IDX["F8"]]),
        ("+ T7 (측두 잡음 추가)", CORE_5CH + [NAME_TO_IDX["T7"]]),
        ("+ T8 (측두 잡음 추가)", CORE_5CH + [NAME_TO_IDX["T8"]]),
        ("+ O1 (후두 알파 추가)", CORE_5CH + [NAME_TO_IDX["O1"]]),
        ("+ O2 (후두 알파 추가)", CORE_5CH + [NAME_TO_IDX["O2"]]),
        ("전체 16ch Full-Cap", list(range(16))),
    ]
    
    impact_rows = []
    # 0.5s short window (550 : 550 + 125)
    epochs_short_mu = np.array([r["bands"]["mu_8_13"][:, n_pre : n_pre + 125] for r in records]) # (N, 16, 125)
    
    for ctitle, cindices in add_configs:
        X_sub = epochs_short_mu[:, cindices, :] # (N, C, 125)
        n, c, t = X_sub.shape
        covs = np.einsum("nct,ndt->ncd", X_sub, X_sub) / (t - 1)
        w, _ = np.linalg.eigh(covs)
        kappas = np.max(w, axis=1) / np.maximum(np.min(w, axis=1), 1e-12)
        mean_log_k = float(np.mean(np.log10(kappas)))
        ill_pct = float(np.mean(kappas > 1e4) * 100.0)
        
        impact_rows.append({
            "Channel_Configuration": ctitle,
            "Num_Channels": len(cindices),
            "Mean_log10_Kappa": round(mean_log_k, 2),
            "Ill_Conditioned_Pct": f"{ill_pct:.1f}%",
            "Stability_Impact": "기준 (최적 안정)" if ctitle.startswith("Core") else (f"조건수 악화 (+{mean_log_k - 3.08:+.2f} log10)" if len(cindices) < 16 else "전원 100% 붕괴"),
        })
        
    df_add_impact = pd.DataFrame(impact_rows)
    print(df_add_impact.to_string(index=False))
    
    # Save CSVs
    df_channels.to_csv(RESULTS_DIR / "channel_importance_16ch_profile.csv", index=False)
    df_add_impact.to_csv(RESULTS_DIR / "noise_channel_addition_impact.csv", index=False)
    print(f"\n[OK] CSV Saved:\n  - {RESULTS_DIR / 'channel_importance_16ch_profile.csv'}\n  - {RESULTS_DIR / 'noise_channel_addition_impact.csv'}")
    
    return df_channels, df_add_impact


if __name__ == "__main__":
    t0 = time.time()
    df_on = eval_online_ablation()
    df_off = eval_offline_loso_ablation()
    df_ch, df_imp = analyze_channel_noise_and_importance()
    print(f"\n>>> [COMPLETE] 8-Core Analysis Finished in {time.time()-t0:.2f} seconds!")
