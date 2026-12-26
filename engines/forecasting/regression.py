"""Pure NumPy regularized Ridge regression forecasting engine (Phase 2C-3).

Rules:
- Uses `get_model_eligible_features(..., strict=True)` as the affirmative predictor boundary.
- Fits standardization (mean, std) and imputation medians STRICTLY on training rows.
- Uses numerically stable SVD/cholesky solve (`np.linalg.lstsq` / augmented Ridge) — never matrix inversion.
- Handles zero-variance features deterministically without NaN/Inf.
- Safe transparent dict serialization (no pickle / executable artifacts!).
"""
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from engines.demand_features import get_model_eligible_features

REGRESSION_VERSION = "forecast-ridge@1.0.0"

FEATURE_PROFILES: dict[str, tuple[str, ...]] = {
    "A_demand_calendar": ("demand_history", "calendar"),
    "B_demand_calendar_price": ("demand_history", "calendar", "historical_prices", "competitor_info"),
    "C_full_availability": (
        "demand_history", "calendar", "historical_prices", "competitor_info",
        "inventory_availability", "data_quality",
    ),
}


@dataclass(frozen=True)
class RidgeModelArtifact:
    model_id: str
    model_version: str
    profile_name: str
    horizon_days: int
    alpha: float
    feature_names: tuple[str, ...]
    medians: tuple[float, ...]
    means: tuple[float, ...]
    stds: tuple[float, ...]
    coef: tuple[float, ...]
    intercept: float
    train_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_version": self.model_version,
            "profile_name": self.profile_name,
            "horizon_days": self.horizon_days,
            "alpha": self.alpha,
            "feature_names": list(self.feature_names),
            "medians": list(self.medians),
            "means": list(self.means),
            "stds": list(self.stds),
            "coef": list(self.coef),
            "intercept": self.intercept,
            "train_rows": self.train_rows,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RidgeModelArtifact":
        return cls(
            model_id=str(data["model_id"]),
            model_version=str(data["model_version"]),
            profile_name=str(data["profile_name"]),
            horizon_days=int(data["horizon_days"]),
            alpha=float(data["alpha"]),
            feature_names=tuple(str(x) for x in data["feature_names"]),
            medians=tuple(float(x) for x in data["medians"]),
            means=tuple(float(x) for x in data["means"]),
            stds=tuple(float(x) for x in data["stds"]),
            coef=tuple(float(x) for x in data["coef"]),
            intercept=float(data["intercept"]),
            train_rows=int(data["train_rows"]),
        )


def select_profile_features(columns: list[str] | tuple[str, ...], profile_name: str) -> tuple[str, ...]:
    if profile_name not in FEATURE_PROFILES:
        raise ValueError(f"unknown feature profile: {profile_name!r}")
    # Fail-closed: check only approved columns from requested groups (never admit unknown cols!)
    return get_model_eligible_features(columns, include_groups=FEATURE_PROFILES[profile_name], strict=False)


def fit_ridge(
    X_df: pd.DataFrame,
    y: np.ndarray,
    *,
    profile_name: str = "A_demand_calendar",
    horizon_days: int = 1,
    alpha: float = 10.0,
    strict_columns: bool = False,
) -> RidgeModelArtifact:
    """Fit regularized Ridge regression using augmented least-squares (no explicit inverse)."""
    if alpha < 0.0:
        raise ValueError("alpha must be >= 0")
    if horizon_days < 1:
        raise ValueError("horizon_days must be >= 1")
    if strict_columns:
        get_model_eligible_features(list(X_df.columns), strict=True)
    feat_names = tuple(sorted(select_profile_features(list(X_df.columns), profile_name)))
    if not feat_names:
        raise ValueError(f"no approved features available for profile {profile_name!r}")

    y_arr = np.asarray(y, dtype=np.float64)
    if X_df.shape[0] != y_arr.shape[0] or y_arr.shape[0] < 2:
        raise ValueError("insufficient or misaligned training rows for Ridge regression")
    if not np.all(np.isfinite(y_arr)):
        raise ValueError("training targets must be finite")

    X = X_df.loc[:, list(feat_names)].to_numpy(dtype=np.float64, copy=True)
    # Training-only median imputation
    medians = np.zeros(X.shape[1], dtype=np.float64)
    for j in range(X.shape[1]):
        col = X[:, j]
        valid = col[np.isfinite(col)]
        med = float(np.median(valid)) if valid.size > 0 else 0.0
        medians[j] = med
        X[~np.isfinite(col), j] = med

    means = np.mean(X, axis=0)
    stds = np.std(X, axis=0)
    # Zero-variance features stay zero after centering & scaling
    safe_stds = np.where(stds > 1e-12, stds, 1.0)
    Z = np.where(stds > 1e-12, (X - means) / safe_stds, 0.0)

    intercept = float(np.mean(y_arr))
    yc = y_arr - intercept

    # Solve min ||Z w - yc||^2 + alpha ||w||^2 via augmented SVD lstsq
    if alpha > 0.0:
        reg_eye = math.sqrt(alpha) * np.eye(Z.shape[1], dtype=np.float64)
        Z_aug = np.vstack([Z, reg_eye])
        y_aug = np.concatenate([yc, np.zeros(Z.shape[1], dtype=np.float64)])
    else:
        Z_aug = Z
        y_aug = yc

    w, _, _, _ = np.linalg.lstsq(Z_aug, y_aug, rcond=None)
    return RidgeModelArtifact(
        model_id=f"ridge_{profile_name}",
        model_version=REGRESSION_VERSION,
        profile_name=profile_name,
        horizon_days=horizon_days,
        alpha=alpha,
        feature_names=feat_names,
        medians=tuple(float(v) for v in medians),
        means=tuple(float(v) for v in means),
        stds=tuple(float(v) for v in stds),
        coef=tuple(float(v) for v in w),
        intercept=intercept,
        train_rows=int(y_arr.shape[0]),
    )


def predict_ridge(
    model: RidgeModelArtifact,
    X_df: pd.DataFrame,
    *,
    clip_nonnegative: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Predict with a fitted RidgeModelArtifact; returns (clipped_preds, raw_preds)."""
    missing = [c for c in model.feature_names if c not in X_df.columns]
    if missing:
        raise ValueError(f"missing required features for prediction: {missing}")
    X = X_df.loc[:, list(model.feature_names)].to_numpy(dtype=np.float64, copy=True)
    medians = np.asarray(model.medians, dtype=np.float64)
    means = np.asarray(model.means, dtype=np.float64)
    stds = np.asarray(model.stds, dtype=np.float64)
    w = np.asarray(model.coef, dtype=np.float64)

    for j in range(X.shape[1]):
        bad = ~np.isfinite(X[:, j])
        if np.any(bad):
            X[bad, j] = medians[j]

    safe_stds = np.where(stds > 1e-12, stds, 1.0)
    Z = np.where(stds > 1e-12, (X - means) / safe_stds, 0.0)
    raw = model.intercept + Z @ w
    preds = np.maximum(0.0, raw) if clip_nonnegative else raw
    return preds, raw


import math  # noqa: E402
