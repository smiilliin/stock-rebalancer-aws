from __future__ import annotations

from dataclasses import dataclass
import numpy as np
from scipy.stats import t as student_t, norm


@dataclass
class PortfolioRiskConfig:
    shock_threshold: float = 1.5
    downside_threshold: float = -0.01
    tail_probability_limit: float = 0.05
    tail_weight: float = 1.0
    ewma_alpha: float = 0.8
    risk_aversion: float = 0.5
    rebalance_band: float = 0.02


class PortfolioRiskAllocator:
    """Connects trained GARCH-t/Kalman models to risk scoring and target weights.

    Call start_interval() BEFORE the interval starts and retain its forecasts.
    Call finish_interval() AFTER the interval closes. It scores the realized
    return against the retained forecast, updates each KF with realized RV,
    and computes the next target allocation.
    """

    def __init__(self, trained_models, strategic_weights,
                 config: PortfolioRiskConfig | None = None):
        self.models = trained_models
        self.base_weights = dict(strategic_weights)
        self.config = config or PortfolioRiskConfig()
        self.ewma_risk = {ticker: 0.0 for ticker in strategic_weights}

    def start_interval(self, interval_index: int):
        """Generate forecasts that must be stored before observing returns."""
        return {
            ticker: model.forecast_interval(interval_index)
            for ticker, model in self.models.items()
            if ticker in self.base_weights
        }

    def finish_interval(
        self,
        prior_forecasts,
        realized_returns,
        realized_variances,
        completed_interval_index,
        realized_daily_returns=None,
    ):
        """Score completed interval, update KFs, and compute next target weights."""
        if realized_daily_returns is not None and completed_interval_index != 3:
            raise ValueError("Daily returns can only be observed after interval 3.")
        if realized_daily_returns is not None:
            missing_tickers = [
                ticker
                for ticker in self.base_weights
                if ticker not in realized_daily_returns
            ]
            if missing_tickers:
                raise ValueError(
                    f"Missing daily returns for tickers: {missing_tickers}"
                )

        c = self.config
        signals = {}

        for ticker, model in self.models.items():
            if ticker not in self.base_weights:
                continue

            f = prior_forecasts[ticker]
            ret = float(realized_returns[ticker])
            rv = float(realized_variances[ticker])

            # PIT uses the distribution forecast before this interval began.
            z = (ret - f["mu"]) / f["scale"]
            pit = float(student_t.cdf(z, df=f["df"]))
            pit = float(np.clip(pit, 1e-10, 1.0 - 1e-10))
            q_score = float(norm.ppf(pit))
            shock = max(0.0, -q_score - c.shock_threshold)

            # Update latent volatility only AFTER scoring the completed interval.
            daily = model.garch.forecast_next()
            fraction = model.interval_fractions[completed_interval_index]
            baseline_interval_variance = daily.variance * fraction
            kf_update = model.kalman.update(
                realized_variance=rv,
                baseline_interval_variance=baseline_interval_variance,
            )
            if realized_daily_returns is not None:
                model.garch.observe(realized_daily_returns[ticker])

            # Downside probability for the NEXT interval, after state update.
            next_index = (completed_interval_index + 1) % 4
            next_f = model.forecast_interval(next_index)
            threshold_z = (c.downside_threshold - next_f["mu"]) / next_f["scale"]
            downside_probability = float(
                student_t.cdf(threshold_z, df=next_f["df"])
            )
            tail_excess = max(
                0.0, downside_probability - c.tail_probability_limit
            )
            instant = shock + c.tail_weight * tail_excess

            previous = self.ewma_risk.get(ticker, instant)
            smoothed = (
                c.ewma_alpha * previous + (1.0 - c.ewma_alpha) * instant
            )
            self.ewma_risk[ticker] = smoothed

            signals[ticker] = {
                "pit": pit,
                "normal_score": q_score,
                "shock_score": shock,
                "downside_probability_next_interval": downside_probability,
                "tail_excess": tail_excess,
                "instantaneous_risk": instant,
                "smoothed_risk": smoothed,
                "kalman_state": kf_update.state,
                "kalman_gain": kf_update.gain,
            }

        raw = {}
        base_total = sum(self.base_weights.values())
        for ticker, base_weight in self.base_weights.items():
            risk = max(0.0, self.ewma_risk.get(ticker, 0.0))
            raw[ticker] = (base_weight / base_total) * np.exp(
                -c.risk_aversion * risk
            )
        weight_total = sum(raw.values())
        target_weights = {ticker: value / weight_total for ticker, value in raw.items()}

        return {
            "target_weights": target_weights,
            "risk_signals": signals,
            "next_interval_forecasts": self.start_interval(
                (completed_interval_index + 1) % 4
            ),
        }

    def apply_rebalance_band(self, current_weights, target_weights):
        """Return desired weights; caller decides how to route orders."""
        output = {}
        for ticker, target in target_weights.items():
            current = current_weights.get(ticker, 0.0)
            output[ticker] = (
                target if abs(target - current) >= self.config.rebalance_band
                else current
            )
        total = sum(output.values())
        if total > 0:
            output = {k: v / total for k, v in output.items()}
        return output
