import unittest

import numpy as np
import pandas as pd

from utility_mix import get_m7_target_weights, get_selected_mix_weights


class TestUtilityMixWeights(unittest.TestCase):
    def test_m7_target_uses_rolling_alpha_grid(self):
        rng = np.random.default_rng(20261223)
        returns = pd.DataFrame(
            rng.normal(0.0002, 0.008, (320, 7)),
            index=pd.bdate_range("2025-01-01", periods=320),
            columns=["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"],
        )

        weights, selected_alpha = get_m7_target_weights(
            returns,
            alpha_grid=np.array([0.0, 0.5, 1.0]),
        )

        self.assertIn(selected_alpha, {0.0, 0.5, 1.0})
        self.assertAlmostEqual(float(weights.sum()), 1.0, places=12)
        self.assertLessEqual(float(weights.max()), 0.5)
        self.assertTrue(np.isfinite(weights.to_numpy()).all())

    def test_matches_umix_main2_reference_weights(self):
        rng = np.random.default_rng(20261220)
        n_days = 252
        factor = rng.normal(0.00025, 0.008, n_days)
        betas = np.array([1.1, 0.7, 0.9, 0.8, 1.2, 0.85, 0.08])
        means = np.array([0.0005, 0.00035, 0.00025, 0.0004, 0.0003, 0.00045, 0.0001])
        idiosyncratic = rng.normal(
            0,
            np.array([0.007, 0.006, 0.009, 0.008, 0.01, 0.007, 0.002]),
            (n_days, len(betas)),
        )
        returns = pd.DataFrame(
            factor[:, None] * betas + means + idiosyncratic,
            index=pd.bdate_range("2025-01-01", periods=n_days),
            columns=["V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"],
        )

        weights, selected_alpha = get_selected_mix_weights(
            returns,
            gamma=6.0,
            n_simulations=250,
            n_mixtures=100,
            mixture_seed=9090,
        )

        expected = np.array(
            [
                0.022265572448,
                0.352738195480,
                0.380156278494,
                0.007747297220,
                0.155743359280,
                0.059458185039,
                0.021891112039,
            ]
        )
        np.testing.assert_allclose(weights.to_numpy(), expected, atol=1e-10)
        self.assertAlmostEqual(selected_alpha, 0.10054809818464894, places=12)
        self.assertAlmostEqual(float(weights.sum()), 1.0, places=12)
        self.assertLessEqual(float(weights.max()), 0.5)


if __name__ == "__main__":
    unittest.main()
