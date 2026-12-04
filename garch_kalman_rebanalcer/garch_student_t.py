from __future__ import annotations

import numpy as np
from scipy.optimize import minimize
from scipy.stats import t as student_t

from models import GarchTParameters, GarchTForecast


class GarchStudentT:
    """Zero-mean GARCH(1,1) with standardized Student-t innovations.

    The conditional mean is fixed to zero in this project baseline.
    The fitted degrees of freedom is estimated jointly with omega/alpha/beta.
    Input returns must be decimals (e.g. 0.01 = 1%).
    """

    def __init__(self, persistence_cap: float = 0.999):
        self.persistence_cap = persistence_cap
        self.params: GarchTParameters | None = None
        self.conditional_variances: np.ndarray | None = None
        self.last_return: float | None = None
        self.last_variance: float | None = None
        self.optimization_result = None

    @staticmethod
    def _variance_path(returns: np.ndarray, omega: float,
                       alpha: float, beta: float) -> np.ndarray:
        n = len(returns)
        h = np.empty(n, dtype=float)
        backcast = max(float(np.var(returns)), 1e-10)
        h[0] = max(omega / max(1.0 - alpha - beta, 1e-6), backcast)
        for i in range(1, n):
            h[i] = omega + alpha * returns[i - 1] ** 2 + beta * h[i - 1]
            h[i] = max(h[i], 1e-12)
        return h

    @staticmethod
    def _unpack(theta):
        omega, alpha, beta, df = theta
        return float(omega), float(alpha), float(beta), float(df)

    def _negative_loglikelihood(self, theta, returns):
        omega, alpha, beta, df = self._unpack(theta)
        if omega <= 0 or alpha < 0 or beta < 0 or df <= 2.05:
            return 1e100
        if alpha + beta >= self.persistence_cap:
            return 1e100

        h = self._variance_path(returns, omega, alpha, beta)
        z = returns / np.sqrt(h)

        # Standardize Student-t innovations to unit variance:
        # z = T * sqrt((df - 2) / df)
        scale_factor = np.sqrt((df - 2.0) / df)
        log_density = (
            student_t.logpdf(z / scale_factor, df=df)
            - np.log(scale_factor)
            - 0.5 * np.log(h)
        )
        if not np.all(np.isfinite(log_density)):
            return 1e100
        return -float(np.sum(log_density))

    def fit(self, returns):
        returns = np.asarray(returns, dtype=float)
        returns = returns[np.isfinite(returns)]
        if returns.ndim != 1 or len(returns) < 100:
            raise ValueError("Provide at least 100 finite daily returns.")
        return_scale = float(np.std(returns))
        if return_scale <= 0:
            raise ValueError("Returns must have non-zero variance.")

        scaled_returns = returns / return_scale
        sample_var = max(float(np.var(scaled_returns)), 1e-8)
        x0 = np.array([
            sample_var * 0.05,
            0.05,
            0.90,
            8.0,
        ])

        bounds = [
            (1e-12, sample_var * 10.0),
            (1e-6, 0.5),
            (1e-6, 0.999),
            (2.05, 100.0),
        ]
        constraints = [{
            "type": "ineq",
            "fun": lambda x: self.persistence_cap - x[1] - x[2] - 1e-8,
        }]

        result = minimize(
            self._negative_loglikelihood,
            x0,
            args=(scaled_returns,),
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"maxiter": 3000, "ftol": 1e-10},
        )
        if not result.success:
            # Retry from a less persistent starting point.
            x1 = np.array([sample_var * 0.10, 0.08, 0.80, 8.0])
            result = minimize(
                self._negative_loglikelihood,
                x1,
                args=(scaled_returns,),
                method="SLSQP",
                bounds=bounds,
                constraints=constraints,
                options={"maxiter": 5000, "ftol": 1e-9},
            )
        if not result.success:
            raise RuntimeError(f"GARCH-t optimization failed: {result.message}")

        scaled_omega, alpha, beta, df = self._unpack(result.x)
        omega = scaled_omega * return_scale**2
        self.params = GarchTParameters(
            mu=0.0, omega=omega, alpha=alpha, beta=beta, df=df
        )
        self.conditional_variances = (
            self._variance_path(scaled_returns, scaled_omega, alpha, beta)
            * return_scale**2
        )
        self.last_return = float(returns[-1])
        self.last_variance = float(self.conditional_variances[-1])
        self.optimization_result = result
        return self

    def forecast_next(self) -> GarchTForecast:
        if self.params is None or self.last_return is None or self.last_variance is None:
            raise RuntimeError("Call fit() before forecast_next().")
        p = self.params
        variance = p.omega + p.alpha * self.last_return**2 + p.beta * self.last_variance
        scale = np.sqrt(variance * (p.df - 2.0) / p.df)
        return GarchTForecast(mu=0.0, variance=float(variance),
                              df=p.df, scale=float(scale))

    def observe(self, realized_return: float) -> GarchTForecast:
        """Advance the daily recursion after observing a return."""
        realized_return = float(realized_return)
        if not np.isfinite(realized_return):
            raise ValueError("realized_return must be finite.")

        observed_variance = self.forecast_next().variance
        self.last_return = realized_return
        self.last_variance = observed_variance
        return self.forecast_next()

    def conditional_scale_path(self):
        if self.conditional_variances is None or self.params is None:
            raise RuntimeError("Call fit() first.")
        return np.sqrt(self.conditional_variances *
                       (self.params.df - 2.0) / self.params.df)
