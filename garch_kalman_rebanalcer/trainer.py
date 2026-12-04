from __future__ import annotations

from dataclasses import dataclass
import numpy as np

from garch_student_t import GarchStudentT
from kalman import LogVarianceKalman


@dataclass
class TrainedTickerModel:
    garch: GarchStudentT
    kalman: LogVarianceKalman
    interval_fractions: tuple[float, ...]
    ticker: str

    def forecast_interval(self, interval_index: int):
        daily = self.garch.forecast_next()
        fraction = self.interval_fractions[interval_index]
        baseline_variance = daily.variance * fraction
        adjusted_variance = self.kalman.adjusted_variance(baseline_variance)
        scale = np.sqrt(adjusted_variance * (daily.df - 2.0) / daily.df)
        return {
            "ticker": self.ticker,
            "mu": 0.0,
            "variance": adjusted_variance,
            "scale": float(scale),
            "df": daily.df,
        }


def train_ticker_model(
    ticker: str,
    daily_returns,
    intraday_realized_variances,
    interval_fractions=(0.25, 0.25, 0.25, 0.25),
):
    """Train both models for one ticker.

    Parameters
    ----------
    daily_returns:
        1D array of daily decimal returns, chronological order.
    intraday_realized_variances:
        2D array [day, interval] of realized variances. Must be aligned with
        daily_returns. Each row contains the four completed intraday intervals.
    interval_fractions:
        Historical shares of daily conditional variance assigned to intervals.
        Must be positive and sum to one. Equal quarters are only a placeholder.

    Training alignment:
      - GARCH conditional_variances[t] is the one-step variance forecast for
        daily_returns[t], generated using information through t-1.
      - For each day/interval, observation y = log(RV / (h_daily * fraction)).
      - Kalman MLE is fit to the chronological flattened y sequence.

    For production, consider separating overnight variance from intraday RV.
    """
    returns = np.asarray(daily_returns, dtype=float)
    rv = np.asarray(intraday_realized_variances, dtype=float)
    fractions = tuple(float(x) for x in interval_fractions)

    if len(fractions) != 4 or any(x <= 0 for x in fractions):
        raise ValueError("Provide four positive interval fractions.")
    if not np.isclose(sum(fractions), 1.0, atol=1e-6):
        raise ValueError("interval_fractions must sum to one.")
    if rv.ndim != 2 or rv.shape[1] != 4:
        raise ValueError("intraday_realized_variances must have shape [days, 4].")
    if len(returns) != rv.shape[0]:
        raise ValueError("daily_returns and intraday RV rows must align.")

    # Fit daily GARCH-t first. Its df is jointly estimated with GARCH parameters.
    garch = GarchStudentT().fit(returns)
    h_daily = garch.conditional_variances

    # Construct KF observations from each day's GARCH conditional variance.
    y_obs = []
    for day in range(len(returns)):
        for k in range(4):
            baseline = max(float(h_daily[day]) * fractions[k], 1e-12)
            realized = max(float(rv[day, k]), 1e-12)
            y_obs.append(np.log(realized / baseline))

    kalman = LogVarianceKalman.fit_mle(y_obs, initial_x=0.0)
    for day in range(len(returns)):
        for k in range(4):
            baseline = max(float(h_daily[day]) * fractions[k], 1e-12)
            realized = max(float(rv[day, k]), 1e-12)
            kalman.update(
                realized_variance=realized,
                baseline_interval_variance=baseline,
            )

    return TrainedTickerModel(
        garch=garch,
        kalman=kalman,
        interval_fractions=fractions,
        ticker=ticker,
    )


def train_universe(data_by_ticker, interval_fractions=(0.25, 0.25, 0.25, 0.25)):
    """Train independently per ticker.

    data_by_ticker[ticker] = {
        "daily_returns": 1D array,
        "intraday_realized_variances": 2D [days, 4]
    }
    """
    trained = {}
    for ticker, data in data_by_ticker.items():
        trained[ticker] = train_ticker_model(
            ticker=ticker,
            daily_returns=data["daily_returns"],
            intraday_realized_variances=data["intraday_realized_variances"],
            interval_fractions=interval_fractions,
        )
    return trained
