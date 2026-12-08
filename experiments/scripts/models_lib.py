# -*- coding: utf-8 -*-
"""
Clean, version-consistent scikit-learn / pyriemann Covariance & Spatial Filtering Model Library.
Used to train brand-new 16ch and 7ch models from scratch without any legacy .joblib dependency.
"""
from __future__ import annotations

import numpy as np
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.covariance import ledoit_wolf, oas
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import MinMaxScaler, StandardScaler
from sklearn.svm import SVC
from mne.decoding import CSP
from pyriemann.classification import MDM
from pyriemann.tangentspace import TangentSpace


class ChannelPercentileClipper(BaseEstimator, TransformerMixin):
    """Leak-free per-channel voltage percentile clipper fitted strictly on training epochs."""

    def __init__(self, p_low: float = 1.0, p_high: float = 99.0):
        self.p_low = p_low
        self.p_high = p_high

    def fit(self, X: np.ndarray, y=None):
        X = np.asarray(X, dtype=np.float64)
        flat = np.transpose(X, (1, 0, 2)).reshape(X.shape[1], -1)
        self.lb_ = np.percentile(flat, self.p_low, axis=1).reshape(1, -1, 1)
        self.ub_ = np.percentile(flat, self.p_high, axis=1).reshape(1, -1, 1)
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        return np.clip(X, self.lb_, self.ub_)


class RegularizedCovTransformer(BaseEstimator, TransformerMixin):
    """
    Computes Symmetric Positive Definite (SPD) spatial covariance matrices (N, C, C)
    from multi-channel EEG epochs (N, C, T).

    reg_method:
      - 'scm_floor': Sample covariance with minimal SPD eigenvalue floor (eps * trace/C)
      - 'oas': Analytical Oracle Approximating Shrinkage
      - 'lw': Analytical Ledoit-Wolf Shrinkage
      - float in (0, 1): Fixed linear shrinkage toward scaled identity
    trace_norm:
      - If True, normalizes each trial covariance by trace(Sigma)/C so day-to-day global
        impedance scale fluctuations cancel out (Ramoser et al. 2000; Barachant et al. 2012).
    """

    def __init__(self, reg_method: str | float = "oas", trace_norm: bool = True, eps: float = 1e-6):
        self.reg_method = reg_method
        self.trace_norm = trace_norm
        self.eps = eps

    def fit(self, X: np.ndarray, y=None):
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=np.float64)
        N, C, T = X.shape
        covs = np.empty((N, C, C), dtype=np.float64)

        for i in range(N):
            xi = X[i]  # (C, T)
            if self.reg_method == "oas":
                c, _ = oas(xi.T, assume_centered=True)
            elif self.reg_method == "lw":
                c, _ = ledoit_wolf(xi.T, assume_centered=True)
            elif self.reg_method == "scm_floor":
                c = (xi @ xi.T) / float(T)
            elif isinstance(self.reg_method, (int, float)):
                alpha = float(self.reg_method)
                scm = (xi @ xi.T) / float(T)
                mu = np.trace(scm) / float(C)
                c = (1.0 - alpha) * scm + alpha * mu * np.eye(C)
            else:
                raise ValueError(f"Unsupported reg_method: {self.reg_method}")

            c = 0.5 * (c + c.T)
            if self.trace_norm:
                scale_tr = max(float(np.trace(c)) / float(C), 1e-24)
                c = c / scale_tr

            # Guarantee strict SPD for Riemannian log-map
            vals, vecs = np.linalg.eigh(c)
            floor = self.eps * max(float(np.mean(vals)), 1e-18)
            vals = np.maximum(vals, floor)
            covs[i] = vecs @ np.diag(vals) @ vecs.T

        return covs


class FilterBankTangentSpaceTransformer(BaseEstimator, TransformerMixin):
    """
    Applies RegularizedCovTransformer + TangentSpace independently per frequency band
    on input X_fb of shape (N, B, C, T), concatenating into (N, B * C*(C+1)//2).
    """

    def __init__(
        self,
        reg_method: str | float = "oas",
        trace_norm: bool = True,
        metric: str = "riemann",
        clip: bool = True,
    ):
        self.reg_method = reg_method
        self.trace_norm = trace_norm
        self.metric = metric
        self.clip = clip

    def fit(self, X_fb: np.ndarray, y=None):
        X_fb = np.asarray(X_fb, dtype=np.float64)
        _, B, _, _ = X_fb.shape
        self.clippers_ = []
        self.covs_ = []
        self.ts_models_ = []
        for b in range(B):
            xb = X_fb[:, b, :, :]
            if self.clip:
                clipper = ChannelPercentileClipper(1.0, 99.0).fit(xb)
                xb = clipper.transform(xb)
                self.clippers_.append(clipper)
            cov_t = RegularizedCovTransformer(reg_method=self.reg_method, trace_norm=self.trace_norm)
            cb = cov_t.fit_transform(xb)
            ts = TangentSpace(metric=self.metric).fit(cb, y)
            self.covs_.append(cov_t)
            self.ts_models_.append(ts)
        return self

    def transform(self, X_fb: np.ndarray) -> np.ndarray:
        X_fb = np.asarray(X_fb, dtype=np.float64)
        feats = []
        for b, (cov_t, ts) in enumerate(zip(self.covs_, self.ts_models_)):
            xb = X_fb[:, b, :, :]
            if self.clip:
                xb = self.clippers_[b].transform(xb)
            cb = cov_t.transform(xb)
            feats.append(ts.transform(cb))
        return np.hstack(feats)


def build_csp_lda_pipeline(
    n_components: int = 4,
    csp_reg: float | str | None = 0.05,
    norm_trace: bool = True,
    lda_shrinkage: str | float | None = "auto",
) -> Pipeline:
    if lda_shrinkage is None:
        clf = LinearDiscriminantAnalysis(solver="svd")
    else:
        clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage=lda_shrinkage)

    return Pipeline([
        ("clip", ChannelPercentileClipper(1.0, 99.0)),
        ("csp", CSP(n_components=n_components, reg=csp_reg, log=True, norm_trace=norm_trace)),
        ("scale", MinMaxScaler(feature_range=(0.0, 1.0))),
        ("clf", clf),
    ])


def build_riemann_mdm_pipeline(
    reg_method: str | float = "oas",
    trace_norm: bool = True,
    metric: str = "riemann",
) -> Pipeline:
    return Pipeline([
        ("clip", ChannelPercentileClipper(1.0, 99.0)),
        ("cov", RegularizedCovTransformer(reg_method=reg_method, trace_norm=trace_norm)),
        ("clf", MDM(metric=metric)),
    ])


def build_riemann_ts_pipeline(
    reg_method: str | float = "oas",
    trace_norm: bool = True,
    metric: str = "riemann",
    clf_kind: str = "logreg",
    C_reg: float = 1.0,
) -> Pipeline:
    if clf_kind == "logreg":
        clf = LogisticRegression(C=C_reg, max_iter=1000, random_state=42)
    elif clf_kind == "slda":
        clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
    elif clf_kind == "lda_unreg":
        clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage=0.01)
    elif clf_kind == "rbf_svm":
        clf = SVC(C=C_reg, kernel="rbf", probability=True, random_state=42)
    else:
        raise ValueError(f"Unknown clf_kind: {clf_kind}")

    return Pipeline([
        ("clip", ChannelPercentileClipper(1.0, 99.0)),
        ("cov", RegularizedCovTransformer(reg_method=reg_method, trace_norm=trace_norm)),
        ("ts", TangentSpace(metric=metric)),
        ("scale", StandardScaler()),
        ("clf", clf),
    ])


def build_fb_riemann_ts_pipeline(
    reg_method: str | float = "oas",
    trace_norm: bool = True,
    clf_kind: str = "logreg",
    C_reg: float = 0.5,
) -> Pipeline:
    if clf_kind == "logreg":
        clf = LogisticRegression(C=C_reg, max_iter=1000, random_state=42)
    elif clf_kind == "slda":
        clf = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
    elif clf_kind == "rbf_svm":
        clf = SVC(C=C_reg, kernel="rbf", probability=True, random_state=42)
    else:
        raise ValueError(f"Unknown clf_kind: {clf_kind}")

    return Pipeline([
        ("fb_ts", FilterBankTangentSpaceTransformer(reg_method=reg_method, trace_norm=trace_norm)),
        ("scale", StandardScaler()),
        ("clf", clf),
    ])
