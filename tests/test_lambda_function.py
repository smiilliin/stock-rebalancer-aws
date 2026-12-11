import unittest
import json
from unittest.mock import patch

from lambda_function import (
    _environment_flag,
    _expected_interval_for_session,
    _log_rebalance_event,
    _submit_rebalance_orders,
    _validate_observations,
    build_order_plan,
    lambda_handler,
    load_or_train_models_for_holdings,
)


class TestLambdaOrderPlan(unittest.TestCase):
    def test_rebalance_event_includes_name_for_each_symbol(self):
        with patch("lambda_function._LOGGER.info") as log_info:
            _log_rebalance_event(
                "rebalance_order_plan",
                None,
                symbols={"379810": {"name": "KODEX 미국나스닥100"}},
            )

        self.assertEqual(
            log_info.call_args.kwargs["extra"]["symbols"],
            [{"symbol": "379810", "name": "KODEX 미국나스닥100"}],
        )
        self.assertEqual(
            log_info.call_args.kwargs["extra"]["symbol_names"],
            {"379810": "KODEX 미국나스닥100"},
        )

    def test_environment_flags_reject_unknown_values(self):
        with patch.dict("os.environ", {"KIS_DRY_RUN": "maybe"}):
            with self.assertRaisesRegex(ValueError, "KIS_DRY_RUN"):
                _environment_flag("KIS_DRY_RUN", "true")

    def test_live_submission_sells_then_recalculates_buys_from_refreshed_cash(self):
        positions = {
            "AAA": {"qty": 100, "market_value": 1000},
            "BBB": {"qty": 50, "market_value": 1000},
        }

        class FakeClient:
            def __init__(self):
                self.submitted = []

            def submit_market_order(self, symbol, side, qty):
                self.submitted.append((symbol, side, qty))

            def account_snapshot(self):
                return {
                    "AAA": {"qty": 50, "market_value": 500},
                    "BBB": {"qty": 50, "market_value": 1000},
                }

            def latest_price(self, ticker):
                return {"AAA": 10, "BBB": 20}[ticker]

            def orderable_cash(self, ticker, price):
                return 600

            def open_orders(self):
                return []

        client = FakeClient()
        prices = {"AAA": 10, "BBB": 20}
        plan = build_order_plan(
            positions,
            {"AAA": 0.25, "BBB": 0.75},
            prices,
            [],
            orderable_cash=100,
        )

        with patch("lambda_function.wait_for_full_sells", return_value=True):
            submitted, status, refreshed_plan = _submit_rebalance_orders(
                client,
                positions,
                {"AAA": 0.25, "BBB": 0.75},
                plan,
            )

        self.assertEqual(status, "submitted")
        self.assertEqual(
            client.submitted,
            [("AAA", "SELL", 50), ("BBB", "BUY", 25)],
        )
        self.assertEqual(
            submitted,
            [
                {"symbol": "AAA", "side": "SELL", "qty": 50},
                {"symbol": "BBB", "side": "BUY", "qty": 25},
            ],
        )
        self.assertEqual(
            next(
                order
                for order in refreshed_plan["orders"]
                if order["symbol"] == "BBB"
            )["qty"],
            25,
        )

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

    def test_accepts_interval_index_as_numeric_string(self):
        observations = _validate_observations(
            {
                "interval_index": " 2 ",
                "realized_returns": {"AAA": 0.01},
                "realized_variances": {"AAA": 0.0001},
            },
            ["AAA"],
        )

        self.assertEqual(observations["interval_index"], 2)

    def test_invalid_interval_index_reports_received_value(self):
        with self.assertRaisesRegex(ValueError, "got 4"):
            _validate_observations(
                {
                    "interval_index": 4,
                    "realized_returns": {"AAA": 0.01},
                    "realized_variances": {"AAA": 0.0001},
                },
                ["AAA"],
            )

    def test_interval_progress_resets_when_korea_session_date_changes(self):
        self.assertEqual(
            _expected_interval_for_session(
                {
                    "session_date": "2026-12-06",
                    "expected_interval_index": 3,
                },
                "2026-12-07",
            ),
            (0, True),
        )

    def test_interval_progress_uses_dynamodb_for_same_session_date(self):
        self.assertEqual(
            _expected_interval_for_session(
                {
                    "session_date": "2026-12-07",
                    "expected_interval_index": 2,
                },
                "2026-12-07",
            ),
            (2, False),
        )

    def test_completed_session_rejects_duplicate_interval_processing(self):
        with self.assertRaisesRegex(ValueError, "already been processed"):
            _expected_interval_for_session(
                {
                    "session_date": "2026-12-07",
                    "expected_interval_index": 0,
                    "session_complete": True,
                },
                "2026-12-07",
            )

    def test_completed_session_resets_on_the_next_date(self):
        self.assertEqual(
            _expected_interval_for_session(
                {
                    "session_date": "2026-12-07",
                    "expected_interval_index": 0,
                    "session_complete": True,
                },
                "2026-12-08",
            ),
            (0, True),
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

            def __init__(self):
                self.positions = {
                    "AAA": {"qty": 100, "market_value": 1000},
                    "BBB": {"qty": 50, "market_value": 1000},
                }
                self.submitted = []

            def account_snapshot(self):
                return {
                    ticker: dict(position)
                    for ticker, position in self.positions.items()
                }

            def latest_price(self, ticker):
                return {"AAA": 10, "BBB": 20}[ticker]

            def orderable_cash(self, ticker, price):
                return 100

            def open_orders(self):
                return []

            def submit_market_order(self, ticker, side, qty):
                self.submitted.append((ticker, side, qty))
                position = self.positions[ticker]
                if side == "SELL":
                    position["qty"] -= qty
                    position["market_value"] -= qty * self.latest_price(ticker)
                else:
                    position["qty"] += qty
                    position["market_value"] += qty * self.latest_price(ticker)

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
        client = FakeClient()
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
        ), patch("lambda_function.KISClient", return_value=client), patch(
            "lambda_function._LOGGER.info"
        ) as log_info:
            with patch.dict(
                "os.environ",
                {"KIS_DRY_RUN": "true", "KIS_ENABLE_ORDERS": "false"},
            ):
                with patch(
                    "lambda_function.build_realized_observations",
                    return_value={
                        "realized_returns": {"AAA": 0.01, "BBB": 0.02},
                        "realized_variances": {"AAA": 0.0001, "BBB": 0.0002},
                    },
                ) as fetch_observations:
                    result = lambda_handler({}, None)
                self.assertEqual(fetch_observations.call_args.args[2], 0)
                next_result = lambda_handler(
                    {
                        "realized_returns": {"AAA": 0.02, "BBB": 0.01},
                        "realized_variances": {"AAA": 0.0002, "BBB": 0.0001},
                    },
                    None,
                )
            with patch.dict(
                "os.environ",
                {
                    "KIS_DRY_RUN": "false",
                    "KIS_ENABLE_ORDERS": "true",
                    "KIS_ENV": "demo",
                },
            ), patch("lambda_function.wait_for_full_sells", return_value=True):
                live_result = lambda_handler(
                    {
                        "interval_index": 2,
                        "realized_returns": {"AAA": 0.01, "BBB": -0.01},
                        "realized_variances": {"AAA": 0.0001, "BBB": 0.0001},
                    },
                    None,
                )
            with patch.dict(
                "os.environ",
                {
                    "KIS_DRY_RUN": "false",
                    "KIS_ENABLE_ORDERS": "true",
                    "KIS_ENV": "demo",
                },
            ), patch(
                "lambda_function._submit_rebalance_orders",
                side_effect=RuntimeError("simulated order submission failure"),
            ), self.assertRaisesRegex(
                RuntimeError,
                "simulated order submission failure",
            ):
                lambda_handler(
                    {
                        "realized_returns": {"AAA": 0.01, "BBB": -0.01},
                        "realized_variances": {"AAA": 0.0001, "BBB": 0.0001},
                        "realized_daily_returns": {"AAA": 0.01, "BBB": 0.02},
                    },
                    None,
                )

        self.assertTrue(result["dry_run"])
        self.assertTrue(result["model_state_persisted"])
        self.assertTrue(next_result["model_state_persisted"])
        self.assertFalse(live_result["dry_run"])
        self.assertEqual(live_result["order_status"], "submitted")
        self.assertEqual(
            client.submitted,
            [("AAA", "SELL", 50), ("BBB", "BUY", 4)],
        )
        self.assertEqual(FakeAllocator.start_calls, [0])
        self.assertEqual(
            FakeAllocator.prior_forecasts[1],
            {"AAA": {"mu": 0.03}, "BBB": {"mu": 0.04}},
        )
        self.assertEqual(
            json.loads(table.item["state"])["expected_interval_index"],
            3,
        )
        self.assertEqual(result["invested_assets"], 2000)
        self.assertEqual(result["orderable_cash"], 100)
        self.assertEqual(result["orders"][0]["target_value"], 500)
        self.assertEqual(
            next(order for order in result["orders"] if order["symbol"] == "BBB")["qty"],
            4,
        )
        json.dumps(result)
        log_records = [
            call.kwargs["extra"]
            for call in log_info.call_args_list
            if call.args == ("rebalance event",)
        ]
        log_events = {record["event"] for record in log_records}
        self.assertTrue(
            {
                "rebalance_observations",
                "rebalance_allocation",
                "rebalance_order_plan",
                "rebalance_execution",
            }.issubset(log_events)
        )
        self.assertTrue(
            all(
                record["symbols"] == [
                    {"symbol": "AAA", "name": "AAA"},
                    {"symbol": "BBB", "name": "BBB"},
                ]
                and record["symbol_names"] == {"AAA": "AAA", "BBB": "BBB"}
                for record in log_records
            )
        )
        dry_run_plan = next(
            record
            for record in log_records
            if record["event"] == "rebalance_order_plan"
            and record["dry_run"]
        )
        self.assertEqual(dry_run_plan["decision"], "dry_run_only")
        live_execution = next(
            record
            for record in log_records
            if record["event"] == "rebalance_execution"
            and not record["dry_run"]
        )
        self.assertEqual(live_execution["order_status"], "submitted")
        self.assertEqual(len(live_execution["submitted_orders"]), 2)
        failed_state = json.loads(table.item["state"])
        self.assertEqual(table.item["version"], 5)
        self.assertEqual(failed_state["expected_interval_index"], 3)
        self.assertEqual(failed_state["pending_expected_interval_index"], 0)
        self.assertEqual(failed_state["execution_status"], "submitting")


if __name__ == "__main__":
    unittest.main()
