from __future__ import annotations

import numpy as np
from scipy.optimize import minimize

from models import KalmanParameters, KalmanUpdate


class LogVarianceKalman:
    """Scalar Kalman filter and Gaussian innovation-MLE trainer.

    State:
        x_k = phi*x_(k-1) + w_k, w_k ~ N(0, q)
    Observation:
        y_k = x_k + v_k, v_k ~ N(0, r)

    y is log(realized interval variance / GARCH baseline interval variance).
    """

    def __init__(self, params: KalmanParameters):
        self.params = params
        self.x = params.initial_x
        self.p = params.initial_p

    @staticmethod
    def _filter_loglikelihood(y, phi, q, r, initial_x=0.0, initial_p=None):
        if initial_p is None:
            initial_p = max(q / max(1.0 - phi * phi, 1e-4), 1e-4)

        x = float(initial_x)
        p = float(initial_p)
        loglik = 0.0

        for obs in y:
            x_pred = phi * x
            p_pred = phi * phi * p + q

            innovation = float(obs - x_pred)
            s = p_pred + r
            if s <= 0 or not np.isfinite(s):
                return 1e100

            loglik += -0.5 * (np.log(2.0 * np.pi * s) +
                              innovation * innovation / s)

            gain = p_pred / s
            x = x_pred + gain * innovation
            p = max((1.0 - gain) * p_pred, 1e-14)

        return float(loglik)

    @classmethod
    def fit_mle(cls, observations, initial_x=0.0):
        y = np.asarray(observations, dtype=float)
        y = y[np.isfinite(y)]
        if y.ndim != 1 or len(y) < 30:
            raise ValueError("Provide at least 30 finite log-variance observations.")

        # Optimize phi directly and q/r in log space to ensure positivity.
        def objective(theta):
            phi = theta[0]
            q = np.exp(theta[1])
            r = np.exp(theta[2])
            return -cls._filter_loglikelihood(
                y, phi, q, r, initial_x=initial_x
            )

        x0 = np.array([0.90, np.log(max(np.var(y) * 0.05, 1e-5)),
                       np.log(max(np.var(y) * 0.50, 1e-5))])
        bounds = [(-0.995, 0.995), (-18.0, 5.0), (-18.0, 5.0)]
        result = minimize(
            objective,
            x0,
            method="L-BFGS-B",
            bounds=bounds,
            options={"maxiter": 3000, "ftol": 1e-12},
        )
        if not result.success:
            retry_x = result.x if np.all(np.isfinite(result.x)) else x0
            result = minimize(
                objective,
                retry_x,
                method="Powell",
                bounds=bounds,
                options={"maxiter": 3000, "ftol": 1e-10},
            )
        if not result.success:
            raise RuntimeError(f"Kalman MLE optimization failed: {result.message}")

        phi = float(result.x[0])
        q = float(np.exp(result.x[1]))
        r = float(np.exp(result.x[2]))
        p0 = max(q / max(1.0 - phi * phi, 1e-4), 1e-6)
        params = KalmanParameters(
            phi=phi, q=q, r=r, initial_x=float(initial_x), initial_p=p0
        )
        model = cls(params)
        model.optimization_result = result
        return model

    def update(self, realized_variance, baseline_interval_variance) -> KalmanUpdate:
        if realized_variance <= 0 or baseline_interval_variance <= 0:
            raise ValueError("Realized and baseline variances must be positive.")

        y = float(np.log(realized_variance / baseline_interval_variance))
        pms = self.params

        x_pred = pms.phi * self.x
        p_pred = pms.phi**2 * self.p + pms.q
        innovation = y - x_pred
        innovation_var = p_pred + pms.r
        gain = p_pred / innovation_var

        self.x = x_pred + gain * innovation
        self.p = max((1.0 - gain) * p_pred, 1e-14)

        return KalmanUpdate(
            state=self.x,
            state_variance=self.p,
            gain=gain,
            observation=y,
        )

    def adjusted_variance(self, baseline_interval_variance):
        return float(baseline_interval_variance * np.exp(self.x))
