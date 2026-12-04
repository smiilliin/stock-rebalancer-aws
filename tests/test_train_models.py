import unittest
from types import SimpleNamespace
from unittest.mock import patch

from train_models import (
    build_yahoo_ticker_map,
    parse_training_tickers,
    train_models,
)
from kalman import LogVarianceKalman


class TestYahooTickerMapping(unittest.TestCase):
    def test_maps_kis_codes_to_yahoo_symbols_and_preserves_kis_keys(self):
        self.assertEqual(
            build_yahoo_ticker_map(["005930", "0064K0"]),
            {
                "005930.KS": "005930",
                "0064K0.KS": "0064K0",
            },
        )

    def test_supports_configured_kosdaq_suffix(self):
        self.assertEqual(
            build_yahoo_ticker_map(["035720"], suffix=".KQ"),
            {"035720.KQ": "035720"},
        )

    def test_rejects_empty_or_suffixed_kis_tickers(self):
        with self.assertRaisesRegex(ValueError, "No training tickers"):
            build_yahoo_ticker_map([])
        with self.assertRaisesRegex(ValueError, "without Yahoo suffixes"):
            build_yahoo_ticker_map(["005930.KS"])

    def test_parses_explicit_ticker_list(self):
        self.assertEqual(
            parse_training_tickers(" 005930, 000660 "),
            ["005930", "000660"],
        )
        with self.assertRaisesRegex(ValueError, "comma-separated"):
            parse_training_tickers("")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse_training_tickers("005930,005930")

    def test_trains_explicit_tickers_and_saves_kis_code_model_keys(self):
        observed = {}
        yahoo_data = {
            "005930.KS": {"daily_returns": [0.1]},
            "000660.KS": {"daily_returns": [0.2]},
        }

        def fake_fetch(tickers, lookback_days):
            self.assertEqual(lookback_days, 700)
            self.assertEqual(set(tickers), set(yahoo_data))
            return yahoo_data

        def fake_train(data):
            observed["training_data"] = data
            return {"trained": object()}

        def fake_save(models, path, metadata):
            observed["models"] = models
            observed["path"] = path
            observed["metadata"] = metadata
            return path

        output = train_models(
            "005930,000660",
            output_path="artifact.json",
            data_fetcher=fake_fetch,
            trainer=fake_train,
            saver=fake_save,
        )

        self.assertEqual(str(output), "artifact.json")
        self.assertEqual(
            set(observed["training_data"]),
            {"005930", "000660"},
        )
        self.assertEqual(
            observed["metadata"]["training_tickers"],
            ["000660", "005930"],
        )


class TestKalmanMLEFallback(unittest.TestCase):
    def test_retries_failed_lbfgsb_with_bounded_powell(self):
        failed = SimpleNamespace(
            success=False,
            x=[0.8, -2.0, -1.0],
            message="ABNORMAL",
        )
        converged = SimpleNamespace(
            success=True,
            x=[0.5, -2.0, -1.0],
        )

        with patch("kalman.minimize", side_effect=[failed, converged]) as minimize:
            model = LogVarianceKalman.fit_mle([0.1] * 30)

        self.assertEqual(minimize.call_count, 2)
        self.assertEqual(minimize.call_args.kwargs["method"], "Powell")
        self.assertEqual(
            minimize.call_args.kwargs["bounds"],
            [(-0.995, 0.995), (-18.0, 5.0), (-18.0, 5.0)],
        )
        self.assertEqual(model.params.phi, 0.5)


if __name__ == "__main__":
    unittest.main()
