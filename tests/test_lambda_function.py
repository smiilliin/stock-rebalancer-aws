import unittest
import json
from unittest.mock import patch

from lambda_function import (
    _validate_observations,
    build_order_plan,
    lambda_handler,
    load_or_train_models_for_holdings,
)


class TestLambdaOrderPlan(unittest.TestCase):
    def test_orderable_cash_limits_buys_but_does_not_change_target_assets(self):
        plan = build_order_plan(
            positions={"AAA": {"qty": 100, "market_value": 1000}},
            target_weights={"AAA": 0.5, "BBB": 0.5},
            prices={"AAA": 10, "BBB": 20},
            open_orders=[],
            orderable_cash=100,
        )

        self.assertEqual(plan["invested_assets"], 1000)
        self.assertEqual(plan["orderable_cash"], 100)
        self.assertEqual(plan["orders"][0]["target_value"], 500)
        buy_order = next(order for order in plan["orders"] if order["symbol"] == "BBB")
        self.assertEqual(buy_order["target_qty"], 25)
        self.assertEqual(buy_order["qty"], 4)
        self.assertEqual(buy_order["action"], "BUY LIMITED (orderable cash)")

    def test_uses_pretrained_models_without_training_when_all_holdings_match(self):
        pretrained = {"AAA": object(), "BBB": object()}

        def unexpected_training_runtime():
            self.fail("Training should not run when every holding has a model")

        models = load_or_train_models_for_holdings(
            {"AAA": {}, "BBB": {}},
            "models.json",
            "cache.json",
            model_loader=lambda path: pretrained,
            training_runtime_loader=unexpected_training_runtime,
        )

        self.assertEqual(models, pretrained)

    def test_trains_and_caches_models_missing_for_account_holdings(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            model_path = Path(directory) / "pretrained.json"
            cache_path = Path(directory) / "fallback.json"
            pretrained = {"AAA": object()}
            cache = {}
            training_calls = []

            def model_loader(path):
                if Path(path) == model_path:
                    return pretrained
                if Path(path) == cache_path and cache_path.exists():
                    return cache.copy()
                raise FileNotFoundError(path)

            def fetch_data(tickers, lookback_days):
                self.assertEqual(tickers, ("BBB.KS",))
                self.assertEqual(lookback_days, 700)
                return {"BBB.KS": {"daily_returns": [0.01]}}

            def train(data):
                training_calls.append(data)
                return {"BBB": object()}

            def save(models, path, metadata):
                cache.update(models)
                Path(path).write_text("cached", encoding="utf-8")
                self.assertEqual(metadata["training_tickers"], ["BBB"])

            def training_runtime_loader():
                return fetch_data, train, save

            positions = {"AAA": {}, "BBB": {}}
            models = load_or_train_models_for_holdings(
                positions,
                model_path,
                cache_path,
                model_loader=model_loader,
                training_runtime_loader=training_runtime_loader,
            )

            self.assertEqual(set(models), set(positions))
            self.assertEqual(len(training_calls), 1)

            cached_models = load_or_train_models_for_holdings(
                positions,
                model_path,
                cache_path,
                model_loader=model_loader,
                training_runtime_loader=training_runtime_loader,
            )

            self.assertEqual(cached_models, models)
            self.assertEqual(len(training_calls), 1)

    def test_requires_daily_returns_after_last_intraday_interval(self):
        with self.assertRaisesRegex(ValueError, "realized_daily_returns is required"):
            _validate_observations(
                {
                    "interval_index": 3,
                    "realized_returns": {"AAA": 0.01},
                    "realized_variances": {"AAA": 0.0001},
                },
                ["AAA"],
            )

    def test_rejects_negative_realized_variance(self):
        with self.assertRaisesRegex(ValueError, "non-negative"):
            _validate_observations(
                {
                    "interval_index": 0,
                    "realized_returns": {"AAA": 0.01},
                    "realized_variances": {"AAA": -0.1},
                },
                ["AAA"],
            )

    def test_handler_returns_dry_run_plan_with_cash_only_as_buy_limit(self):
        class FakeAllocator:
            start_calls = []
            prior_forecasts = []

            def __init__(self, models, weights, config):
                self.weights = weights
                self.ewma_risk = {}

            def start_interval(self, interval_index):
                self.start_calls.append(interval_index)
                return {"AAA": {"mu": 0.01}, "BBB": {"mu": 0.02}}

            def finish_interval(self, **kwargs):
                self.prior_forecasts.append(kwargs["prior_forecasts"])
                return {
                    "target_weights": {"AAA": 0.25, "BBB": 0.75},
                    "risk_signals": {},
                    "next_interval_forecasts": {
                        "AAA": {"mu": 0.03},
                        "BBB": {"mu": 0.04},
                    },
                }

            def apply_rebalance_band(self, current_weights, target_weights):
                return target_weights

        class FakeClient:
            account = "1234567801"

            def account_snapshot(self):
                return {
                    "AAA": {"qty": 100, "market_value": 1000},
                    "BBB": {"qty": 50, "market_value": 1000},
                }

            def latest_price(self, ticker):
                return {"AAA": 10, "BBB": 20}[ticker]

            def orderable_cash(self, ticker, price):
                return 100

            def open_orders(self):
                return []

        class FakeTable:
            def __init__(self):
                self.item = None

            def get_item(self, **kwargs):
                return {"Item": self.item} if self.item else {}

            def put_item(self, **kwargs):
                if kwargs["ConditionExpression"] == "attribute_not_exists(portfolio_id)":
                    if self.item is not None:
                        raise AssertionError("Expected a new state item")
                else:
                    self.assert_expected_version(kwargs)
                self.item = kwargs["Item"]

            def assert_expected_version(self, kwargs):
                expected_version = kwargs["ExpressionAttributeValues"][
                    ":expected_version"
                ]
                if self.item["version"] != expected_version:
                    raise AssertionError("Unexpected state version")

        table = FakeTable()
        with patch("lambda_function._get_state_table", return_value=table), patch(
            "lambda_function._load_garch_runtime",
            return_value=(
                lambda path: {"AAA": object(), "BBB": object()},
                lambda models, path: None,
                FakeAllocator,
                lambda **kwargs: object(),
            ),
        ), patch(
            "lambda_function._serialize_models",
            return_value='{"models":{}}',
        ), patch("lambda_function.KISClient", return_value=FakeClient()):
            result = lambda_handler(
                {
                    "interval_index": 0,
                    "realized_returns": {"AAA": 0.01, "BBB": 0.02},
                    "realized_variances": {"AAA": 0.0001, "BBB": 0.0002},
                },
                None,
            )
            next_result = lambda_handler(
                {
                    "interval_index": 1,
                    "realized_returns": {"AAA": 0.02, "BBB": 0.01},
                    "realized_variances": {"AAA": 0.0002, "BBB": 0.0001},
                },
                None,
            )

        self.assertTrue(result["dry_run"])
        self.assertTrue(result["model_state_persisted"])
        self.assertTrue(next_result["model_state_persisted"])
        self.assertEqual(table.item["version"], 2)
        self.assertEqual(FakeAllocator.start_calls, [0])
        self.assertEqual(
            FakeAllocator.prior_forecasts[1],
            {"AAA": {"mu": 0.03}, "BBB": {"mu": 0.04}},
        )
        self.assertEqual(
            json.loads(table.item["state"])["expected_interval_index"],
            2,
        )
        self.assertEqual(result["invested_assets"], 2000)
        self.assertEqual(result["orderable_cash"], 100)
        self.assertEqual(result["orders"][0]["target_value"], 500)
        self.assertEqual(
            next(order for order in result["orders"] if order["symbol"] == "BBB")["qty"],
            4,
        )
        json.dumps(result)


if __name__ == "__main__":
    unittest.main()
