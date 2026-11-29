"""Monitoring MLOps anti-drift : Population Stability Index (PSI) et Brier Score glissant."""

from collections.abc import Collection, Sequence

import numpy as np

# Les features temporelles cycliques (heure du jour) créent systématiquement un faux
# positif PSI sur une fenêtre glissante < 24h (ex: 120 bougies M5 = 10h) comparée aux
# quantiles d'entraînement couvrant 24h. Elles sont donc exclues par défaut du PSI.
CYCLICAL_TIME_FEATURES: frozenset[str] = frozenset({"hour_sin", "hour_cos"})


def compute_feature_quantiles(X: np.ndarray, feature_columns: Sequence[str], n_bins: int = 5) -> dict[str, list[float]]:
    """Calcule les bornes de quantiles d'entraînement pour chaque feature."""
    if X is None or len(X) < n_bins:
        return {}
    quantiles: dict[str, list[float]] = {}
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


def compute_psi(
    expected_edges: dict[str, list[float]],
    live_matrix: np.ndarray,
    feature_columns: Sequence[str],
    excluded_features: Collection[str] | None = CYCLICAL_TIME_FEATURES,
) -> dict[str, float]:
    """Calcule le PSI (Population Stability Index) par feature sur un échantillon live."""
    if not expected_edges or live_matrix is None or len(live_matrix) < 10:
        return {}
    excluded = set(excluded_features) if excluded_features else set()
    psi_scores: dict[str, float] = {}
    eps = 1e-4
    for idx, col in enumerate(feature_columns):
        if col in excluded:
            continue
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
