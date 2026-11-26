"""Monitoring MLOps anti-drift : Population Stability Index (PSI) et Brier Score glissant."""

from typing import Dict, List, Sequence
import numpy as np


def compute_feature_quantiles(X: np.ndarray, feature_columns: Sequence[str], n_bins: int = 5) -> Dict[str, List[float]]:
    """Calcule les bornes de quantiles d'entraînement pour chaque feature."""
    if X is None or len(X) < n_bins:
        return {}
    quantiles: Dict[str, List[float]] = {}
    pcts = np.linspace(0.0, 100.0, n_bins + 1)
    for idx, col in enumerate(feature_columns):
        if idx >= X.shape[1]:
            break
        col_vals = X[:, idx]
        col_vals = col_vals[np.isfinite(col_vals)]
        if len(col_vals) < n_bins:
            continue
        edges = np.percentile(col_vals, pcts)
        quantiles[str(col)] = [round(float(v), 6) for v in edges]
    return quantiles


def compute_psi(expected_edges: Dict[str, List[float]], live_matrix: np.ndarray, feature_columns: Sequence[str]) -> Dict[str, float]:
    """Calcule le PSI (Population Stability Index) par feature sur un échantillon live."""
    if not expected_edges or live_matrix is None or len(live_matrix) < 10:
        return {}
    psi_scores: Dict[str, float] = {}
    eps = 1e-4
    for idx, col in enumerate(feature_columns):
        edges = expected_edges.get(col)
        if not edges or len(edges) < 3 or idx >= live_matrix.shape[1]:
            continue
        vals = live_matrix[:, idx]
        vals = vals[np.isfinite(vals)]
        if len(vals) < 10:
            continue
        n_bins = len(edges) - 1
        expected_pct = np.full(n_bins, 1.0 / n_bins, dtype=np.float64)
        bin_edges = np.asarray(edges, dtype=np.float64)
        bin_edges[0] = -np.inf
        bin_edges[-1] = np.inf
        # Assurer la croissance stricte des bornes
        for b in range(1, len(bin_edges) - 1):
            if bin_edges[b] <= bin_edges[b - 1]:
                bin_edges[b] = bin_edges[b - 1] + 1e-9
        counts, _ = np.histogram(vals, bins=bin_edges)
        actual_pct = np.clip(counts / max(1, counts.sum()), eps, 1.0)
        expected_pct = np.clip(expected_pct, eps, 1.0)
        psi = float(np.sum((actual_pct - expected_pct) * np.log(actual_pct / expected_pct)))
        psi_scores[col] = round(max(0.0, psi), 4)
    return psi_scores


def compute_brier_score(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    """Calcule le Brier Score glissant : < 0.25 meilleur que le hasard."""
    if not probs or len(probs) != len(outcomes):
        return 0.25
    p = np.clip(np.asarray(probs, dtype=np.float64), 0.0, 1.0)
    y = np.asarray(outcomes, dtype=np.float64)
    return round(float(np.mean((p - y) ** 2)), 4)
