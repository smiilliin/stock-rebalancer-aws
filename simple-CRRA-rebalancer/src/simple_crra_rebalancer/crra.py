import numpy as np
import pandas as pd


def U(c: float, gamma: float) -> float:
    if gamma == 1:
        return np.log(c)
    else:
        return (c ** (1 - gamma)) / (1 - gamma)


# differrential of utility function
def dU(c: float, gamma: float) -> float:
    if gamma == 1:
        return 1 / c
    else:
        return c ** (-gamma)


def objective_function(
    returns: pd.DataFrame, weights: np.ndarray, gamma: float
) -> float:
    portfolio_returns = returns.to_numpy() @ weights
    gross_returns = 1 + portfolio_returns
    if np.any(gross_returns <= 0):
        return -np.inf

    return float(np.mean(U(gross_returns, gamma)))


def get_best_weights(
    returns: pd.DataFrame,
    gamma: float,
    n_simulations: int = 20000,
    random_seed: int | None = None,
) -> pd.Series:
    rng = np.random.default_rng(random_seed)
    n_assets = len(returns.columns)

    candidate_weights = np.vstack(
        (
            np.eye(
                n_assets
            ),  # a case where allocation of an asset is allocated to 100%
            rng.dirichlet(np.ones(n_assets), n_simulations),
        )
    )
    returns_array = returns.to_numpy()
    expected_utilities = []
    batch_size = 2048

    for start in range(0, len(candidate_weights), batch_size):
        candidates = candidate_weights[start : start + batch_size]
        gross_returns = 1 + returns_array @ candidates.T
        valid = np.all(gross_returns > 0, axis=0)
        candidate_utilities = np.full(len(candidates), -np.inf)

        if np.any(valid):
            valid_gross_returns = gross_returns[:, valid]
            if gamma == 1:
                utilities = np.log(valid_gross_returns)
            else:
                utilities = valid_gross_returns ** (1 - gamma) / (1 - gamma)
            candidate_utilities[valid] = np.mean(utilities, axis=0)

        expected_utilities.append(candidate_utilities)

    best_index = np.argmax(np.concatenate(expected_utilities))
    best_weights = pd.Series(
        candidate_weights[best_index],
        index=returns.columns,
    )

    return best_weights


def _get_period_weights(
    returns: pd.DataFrame,
    gamma: float,
    frequency: str,
    n_simulations: int,
    random_seed: int | None,
) -> pd.DataFrame:
    if not isinstance(returns.index, pd.DatetimeIndex):
        raise TypeError("returns must have a DatetimeIndex")

    returns = returns.sort_index().dropna()
    periods = returns.index.to_period(frequency).unique()
    weights_by_month = []
    weight_periods = []

    for period in periods:
        period_start = period.start_time
        if returns.index.tz is not None:
            period_start = period_start.tz_localize(returns.index.tz)

        historical_returns = returns.loc[returns.index < period_start]
        if historical_returns.empty:
            continue

        weights_by_month.append(
            get_best_weights(
                historical_returns, gamma, n_simulations, random_seed
            )
        )
        weight_periods.append(period)

    monthly_weights = pd.DataFrame(
        weights_by_month,
        index=pd.PeriodIndex(weight_periods, freq=frequency),
        columns=returns.columns,
    )
    monthly_weights.index.name = "period"
    return monthly_weights


def get_monthly_weights(
    returns: pd.DataFrame,
    gamma: float,
    n_simulations: int = 20000,
    random_seed: int | None = None,
) -> pd.DataFrame:
    """Optimize each month using only returns observed before that month."""
    return _get_period_weights(returns, gamma, "M", n_simulations, random_seed)


def get_weekly_weights(
    returns: pd.DataFrame,
    gamma: float,
    n_simulations: int = 20000,
    random_seed: int | None = None,
) -> pd.DataFrame:
    """Optimize each week using only returns observed before that week."""
    return _get_period_weights(
        returns, gamma, "W-SUN", n_simulations, random_seed
    )


def kalman_filter_weights(
    observations: pd.DataFrame,
    process_noise: float = 0.0004,
    observation_noise: float = 0.01,
) -> pd.DataFrame:
    """Filter weekly weight observations with an isotropic random-walk model."""
    if process_noise < 0 or observation_noise <= 0:
        raise ValueError(
            "process_noise must be non-negative and observation_noise positive"
        )
    if observations.empty:
        return observations.copy()

    observed_weights = observations.to_numpy(dtype=float)
    if not np.isfinite(observed_weights).all():
        raise ValueError("observations must contain only finite weights")

    filtered_weights = np.empty_like(observed_weights)
    state = observed_weights[0].copy()
    state_variance = observation_noise
    filtered_weights[0] = state

    for index, observed in enumerate(observed_weights[1:], start=1):
        predicted_variance = state_variance + process_noise
        kalman_gain = predicted_variance / (
            predicted_variance + observation_noise
        )
        state = state + kalman_gain * (observed - state)
        state_variance = (1 - kalman_gain) * predicted_variance
        filtered_weights[index] = state

    return pd.DataFrame(
        filtered_weights,
        index=observations.index,
        columns=observations.columns,
    )
