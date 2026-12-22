"""Walk-forward CRRA/log utility mixtures used for live target weights."""

from __future__ import annotations

import numpy as np
import pandas as pd


def _exp_weights(n: int, half_life_days: float) -> np.ndarray:
    ages = np.arange(n - 1, -1, -1)
    weights = np.exp2(-ages / half_life_days)
    return weights / weights.sum()


def _regularize(
    history: pd.DataFrame,
    *,
    half_life_days: float,
    mean_shrinkage: float,
    covariance_shrinkage: float,
) -> np.ndarray:
    values = history.to_numpy(dtype=float)
    probabilities = _exp_weights(len(values), half_life_days)
    mean = probabilities @ values
    centered = values - mean
    covariance = (centered * probabilities[:, None]).T @ centered

    market = values @ np.full(values.shape[1], 1 / values.shape[1])
    market_centered = market - probabilities @ market
    market_variance = max(float(probabilities @ (market_centered**2)), 1e-12)
    beta = (centered * probabilities[:, None]).T @ market_centered / market_variance
    residual = centered - np.outer(market_centered, beta)
    residual_variance = probabilities @ (residual**2)
    target = np.outer(beta, beta) * market_variance + np.diag(residual_variance)
    target_covariance = (
        (1 - covariance_shrinkage) * covariance + covariance_shrinkage * target
    )

    eigenvalues, eigenvectors = np.linalg.eigh(
        covariance + np.eye(len(mean)) * 1e-12
    )
    inverse_root = eigenvectors @ np.diag(
        1 / np.sqrt(np.maximum(eigenvalues, 1e-12))
    ) @ eigenvectors.T
    target_values, target_vectors = np.linalg.eigh(
        target_covariance + np.eye(len(mean)) * 1e-12
    )
    target_root = target_vectors @ np.diag(
        np.sqrt(np.maximum(target_values, 1e-12))
    ) @ target_vectors.T
    transform = inverse_root @ target_root
    return centered @ transform + mean * (1 - mean_shrinkage)


def _candidate_weights(
    n_assets: int,
    *,
    n_simulations: int,
    max_weight: float,
    seed: int,
) -> np.ndarray:
    if max_weight * n_assets < 1 - 1e-12:
        raise ValueError("max_weight is too small for the number of assets")
    rng = np.random.default_rng(seed)
    weights = np.minimum(
        rng.dirichlet(np.ones(n_assets), n_simulations), max_weight
    )
    for _ in range(n_assets):
        residual = 1 - weights.sum(axis=1)
        if np.all(residual <= 1e-12):
            break
        room = np.maximum(max_weight - weights, 0)
        room_sum = room.sum(axis=1, keepdims=True)
        weights += room * np.divide(
            residual[:, None],
            room_sum,
            out=np.zeros_like(room),
            where=room_sum > 0,
        )
    return np.vstack((weights, np.full((1, n_assets), 1 / n_assets)))


def _block_growth(values: np.ndarray, horizon_days: int) -> np.ndarray:
    return np.vstack(
        [
            np.prod(1 + values[start : start + horizon_days], axis=0)
            for start in range(len(values) - horizon_days + 1)
        ]
    )


def _candidate_scores(
    history: pd.DataFrame,
    candidates: np.ndarray,
    *,
    horizon_days: int,
    gamma: float,
    half_life_days: float,
) -> tuple[np.ndarray, np.ndarray]:
    crra_values = _regularize(
        history,
        half_life_days=half_life_days,
        mean_shrinkage=1.0,
        covariance_shrinkage=0.4,
    )
    log_values = _regularize(
        history,
        half_life_days=half_life_days,
        mean_shrinkage=0.5,
        covariance_shrinkage=0.4,
    )
    crra_growth = _block_growth(crra_values, horizon_days)
    log_growth = _block_growth(log_values, horizon_days)
    block_ends = np.arange(horizon_days - 1, len(history))
    sample_weights = np.exp2(
        -(len(history) - 1 - block_ends) / half_life_days
    )
    sample_weights /= sample_weights.sum()

    crra_terminal = crra_growth @ candidates.T
    log_terminal = log_growth @ candidates.T
    valid = np.all(crra_terminal > 0, axis=0) & np.all(log_terminal > 0, axis=0)
    if not np.any(valid):
        raise RuntimeError("No valid portfolio candidates for utility optimization")
    crra_gross = crra_terminal[:, valid]
    log_gross = log_terminal[:, valid]
    crra_scores = sample_weights @ (
        crra_gross ** (1 - gamma) / (1 - gamma)
    )
    log_scores = sample_weights @ np.log(log_gross)
    crra_std = crra_scores.std()
    log_std = log_scores.std()
    crra_scores = (crra_scores - crra_scores.mean()) / (
        crra_std if crra_std > 1e-12 else 1.0
    )
    log_scores = (log_scores - log_scores.mean()) / (
        log_std if log_std > 1e-12 else 1.0
    )
    return valid, np.vstack((crra_scores, log_scores))


def _summarize(path: np.ndarray) -> tuple[float, float, float]:
    wealth = np.cumprod(1 + path)
    cagr = float(wealth[-1] ** (252 / len(path)) - 1) if wealth[-1] > 0 else np.nan
    peak = np.maximum.accumulate(np.r_[1.0, wealth])[1:]
    drawdown = float(np.min(wealth / peak - 1))
    std = float(np.std(path, ddof=1)) if len(path) > 1 else 0.0
    sharpe = float(np.mean(path) / std * np.sqrt(252)) if std > 0 else np.nan
    return cagr, drawdown, sharpe


def _select_rolling_alpha(
    paths: dict[float, list[float]],
    *,
    lookback_days: int,
    log_cagr_retention: float,
) -> float:
    """Rank alpha shadow portfolios over the trailing realized window."""
    metrics = {
        alpha: _summarize(np.asarray(path[-lookback_days:], dtype=float))
        for alpha, path in paths.items()
        if len(path) >= lookback_days
    }
    if 0.0 not in metrics:
        raise ValueError("Insufficient realized shadow returns for rolling alpha")

    log_cagr = metrics[0.0][0]
    eligible = (
        [alpha for alpha, values in metrics.items()
         if values[0] >= log_cagr_retention * log_cagr]
        if np.isfinite(log_cagr) and log_cagr > 0
        else []
    )
    pool = eligible or list(metrics)
    return max(
        pool,
        key=lambda alpha: (
            metrics[alpha][1],
            metrics[alpha][2] if np.isfinite(metrics[alpha][2]) else -np.inf,
            -alpha,
        ),
    )


def get_m7_target_weights(
    returns: pd.DataFrame,
    *,
    gamma: float = 6.0,
    horizon_days: int = 20,
    n_simulations: int = 250,
    half_life_days: float = 126.0,
    max_weight: float = 0.5,
    min_history_days: int = 126,
    random_seed: int = 42,
    alpha_lookback_days: int = 126,
    alpha_update_interval: int = 20,
    log_cagr_retention: float = 0.90,
    initial_alpha: float = 0.30,
    alpha_grid: np.ndarray | None = None,
    transaction_cost_bps: float = 10.0,
) -> tuple[pd.Series, float]:
    """Recreate M7 rolling-alpha target selection from prior daily returns.

    Shadow portfolios use direct utility-selected weekly targets and account
    for the same 10 bps rebalance cost as the reference M7 procedure. The
    returned target is then intended for the live 10% weight-inertia step.
    """
    if not isinstance(returns.index, pd.DatetimeIndex):
        raise TypeError("returns must have a DatetimeIndex")
    returns = returns.sort_index().dropna()
    if returns.empty or np.any(1 + returns.to_numpy(dtype=float) <= 0):
        raise ValueError("returns must be non-empty with returns greater than -100%")
    if alpha_lookback_days <= 0 or alpha_update_interval <= 0:
        raise ValueError("Alpha lookback and update interval must be positive")

    alphas = np.asarray(
        np.round(np.linspace(0.0, 1.0, 21), 2)
        if alpha_grid is None else alpha_grid,
        dtype=float,
    )
    if not np.any(np.isclose(alphas, 0.0)):
        raise ValueError("alpha_grid must include pure-log alpha 0.0")
    alphas = np.unique(alphas)
    alpha_log = float(alphas[np.argmin(np.abs(alphas))])

    periods = returns.index.to_period("W-SUN")
    prepared = []
    for period_index, period in enumerate(periods.unique()):
        period_start = period.start_time
        if returns.index.tz is not None:
            period_start = period_start.tz_localize(returns.index.tz)
        history = returns.loc[returns.index < period_start]
        if len(history) < max(min_history_days, horizon_days):
            continue
        candidates = _candidate_weights(
            len(returns.columns),
            n_simulations=n_simulations,
            max_weight=max_weight,
            seed=random_seed + period_index,
        )
        valid, scores = _candidate_scores(
            history,
            candidates,
            horizon_days=horizon_days,
            gamma=gamma,
            half_life_days=half_life_days,
        )
        prepared.append((
            candidates[valid], scores, returns.loc[periods == period]
        ))

    if not prepared:
        raise ValueError(
            f"At least {min_history_days + horizon_days} daily returns are needed "
            "to form M7 rolling-alpha shadow portfolios"
        )

    paths = {float(alpha): [] for alpha in alphas}
    holdings = {float(alpha): np.zeros(len(returns.columns)) for alpha in alphas}
    rolling_alpha = float(initial_alpha)
    last_update_count: int | None = None
    cost_rate = transaction_cost_bps / 10000.0

    def maybe_update_alpha() -> None:
        nonlocal rolling_alpha, last_update_count
        realized_count = len(paths[alpha_log])
        enough_history = realized_count >= alpha_lookback_days
        update_due = enough_history and (
            last_update_count is None
            or realized_count - last_update_count >= alpha_update_interval
        )
        if update_due:
            rolling_alpha = _select_rolling_alpha(
                paths,
                lookback_days=alpha_lookback_days,
                log_cagr_retention=log_cagr_retention,
            )
            last_update_count = realized_count

    for candidates, scores, block in prepared:
        maybe_update_alpha()
        asset_growth = (1 + block).cumprod().to_numpy(dtype=float)
        for alpha in alphas:
            alpha = float(alpha)
            target = candidates[
                np.argmax(alpha * scores[0] + (1 - alpha) * scores[1])
            ]
            prior = holdings[alpha]
            turnover = (
                1.0 if not np.any(prior)
                else 0.5 * float(np.abs(target - prior).sum())
            )
            portfolio_growth = asset_growth @ target
            daily = np.empty(len(block), dtype=float)
            daily[0] = portfolio_growth[0] * (1 - turnover * cost_rate) - 1
            if len(block) > 1:
                daily[1:] = portfolio_growth[1:] / portfolio_growth[:-1] - 1
            paths[alpha].extend(daily.tolist())
            end_values = target * asset_growth[-1]
            holdings[alpha] = end_values / end_values.sum()

    # The live rebalance occurs after the final available historical block,
    # so incorporate its now-realized returns before selecting today's alpha.
    maybe_update_alpha()
    candidates = _candidate_weights(
        len(returns.columns),
        n_simulations=n_simulations,
        max_weight=max_weight,
        seed=random_seed + len(periods.unique()),
    )
    valid, scores = _candidate_scores(
        returns,
        candidates,
        horizon_days=horizon_days,
        gamma=gamma,
        half_life_days=half_life_days,
    )
    target = candidates[valid][
        np.argmax(rolling_alpha * scores[0] + (1 - rolling_alpha) * scores[1])
    ]
    return pd.Series(target, index=returns.columns), rolling_alpha


def get_selected_mix_weights(
    returns: pd.DataFrame,
    *,
    gamma: float = 6.0,
    horizon_days: int = 20,
    n_simulations: int = 250,
    n_mixtures: int = 100,
    half_life_days: float = 126.0,
    max_weight: float = 0.5,
    min_history_days: int = 126,
    random_seed: int = 42,
    mixture_seed: int = 9090,
) -> tuple[pd.Series, float]:
    """Select a utility mixture by walk-forward CAGR and drawdown."""
    if not isinstance(returns.index, pd.DatetimeIndex):
        raise TypeError("returns must have a DatetimeIndex")
    returns = returns.sort_index().dropna()
    if returns.empty:
        raise ValueError("returns must not be empty")
    if np.any(1 + returns.to_numpy(dtype=float) <= 0):
        raise ValueError("returns must be greater than -100%")

    periods = returns.index.to_period("W-SUN")
    mixture_rng = np.random.default_rng(mixture_seed)
    alphas = np.r_[0.0, 1.0, mixture_rng.uniform(0, 1, n_mixtures)]
    prepared = []

    for period_index, period in enumerate(periods.unique()):
        period_start = period.start_time
        if returns.index.tz is not None:
            period_start = period_start.tz_localize(returns.index.tz)
        history = returns.loc[returns.index < period_start]
        if len(history) < max(min_history_days, horizon_days):
            continue
        candidate_rng_seed = random_seed + period_index
        candidates = _candidate_weights(
            len(returns.columns),
            n_simulations=n_simulations,
            max_weight=max_weight,
            seed=candidate_rng_seed,
        )
        valid, scores = _candidate_scores(
            history,
            candidates,
            horizon_days=horizon_days,
            gamma=gamma,
            half_life_days=half_life_days,
        )
        block = returns.loc[periods == period]
        prepared.append((candidates[valid], scores, block))

    if not prepared:
        raise ValueError(
            f"At least {min_history_days + horizon_days} daily returns are needed "
            "to select the utility mixture"
        )

    paths: dict[float, list[float]] = {float(alpha): [] for alpha in alphas}
    holdings = {float(alpha): np.zeros(len(returns.columns)) for alpha in alphas}
    cost_rate = 10 / 10000
    for candidates, scores, block in prepared:
        asset_growth = (1 + block).cumprod().to_numpy()
        for alpha in alphas:
            alpha = float(alpha)
            target = candidates[
                np.argmax(alpha * scores[0] + (1 - alpha) * scores[1])
            ]
            prior = holdings[alpha]
            turnover = (
                1.0
                if not np.any(prior)
                else 0.5 * float(np.abs(target - prior).sum())
            )
            portfolio_growth = asset_growth @ target
            daily = np.empty(len(block))
            daily[0] = portfolio_growth[0] * (1 - turnover * cost_rate) - 1
            daily[1:] = portfolio_growth[1:] / portfolio_growth[:-1] - 1
            paths[alpha].extend(daily.tolist())
            end_values = target * asset_growth[-1]
            holdings[alpha] = end_values / end_values.sum()

    metrics = {alpha: _summarize(np.asarray(path)) for alpha, path in paths.items()}
    log_cagr = metrics[0.0][0]
    eligible = [
        alpha
        for alpha, (cagr, _, _) in metrics.items()
        if cagr / log_cagr >= 0.90
    ] if log_cagr > 0 else []
    pool = eligible if eligible else list(metrics)
    selected_alpha = max(
        pool,
        key=lambda alpha: (metrics[alpha][1], metrics[alpha][2], -alpha),
    )

    final_candidates = _candidate_weights(
        len(returns.columns),
        n_simulations=n_simulations,
        max_weight=max_weight,
        seed=random_seed + len(periods.unique()),
    )
    valid, scores = _candidate_scores(
        returns,
        final_candidates,
        horizon_days=horizon_days,
        gamma=gamma,
        half_life_days=half_life_days,
    )
    final_candidates = final_candidates[valid]
    target = final_candidates[
        np.argmax(selected_alpha * scores[0] + (1 - selected_alpha) * scores[1])
    ]
    return pd.Series(target, index=returns.columns), selected_alpha
