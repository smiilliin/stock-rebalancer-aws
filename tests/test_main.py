import unittest
import json
from io import BytesIO, StringIO
from contextlib import redirect_stdout
from unittest.mock import patch

from main import (
    build_target_weights,
    build_unexpected_sell_orders,
    calculate_orders,
    fetch_leverage,
    print_plan,
)


class TestUnexpectedSellOrders(unittest.TestCase):
    def test_builds_sell_orders_for_non_target_holdings(self):
        positions = {
            "379810": {"qty": 2, "market_value": 50000},
            "411060": {"qty": 3, "market_value": 60000},
        }
        target_weights = {"379810": 0.35}

        orders = build_unexpected_sell_orders(
            positions, target_weights, []
        )

        self.assertEqual(
            orders,
            [{"symbol": "411060", "qty": 3, "market_value": 60000}],
        )

    def test_refuses_duplicate_sell_for_open_order(self):
        positions = {"411060": {"qty": 3, "market_value": 60000}}

        with self.assertRaisesRegex(RuntimeError, "open order"):
            build_unexpected_sell_orders(
                positions, {"379810": 0.35}, [{"pdno": "411060"}]
            )


class TestDynamicLeverageWeights(unittest.TestCase):
    def test_fetches_numeric_leverage_from_json(self):
        response = BytesIO(json.dumps({"leverage": 0.75}).encode())
        with patch("main.urlopen", return_value=response):
            self.assertEqual(fetch_leverage("https://example.test/leverage.json"), 0.75)

    def test_rejects_leverage_outside_stock_and_cash_range(self):
        response = BytesIO(json.dumps({"leverage": 1.25}).encode())
        with patch("main.urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "between 0 and 1"):
                fetch_leverage("https://example.test/leverage.json")

    def test_orderable_cash_is_not_added_to_rebalancing_assets(self):
        with patch("main.fetch_leverage", return_value=0.7914726131324314):
            weights = build_target_weights()

        self.assertAlmostEqual(sum(weights.values()), 0.7914726131324314)
        self.assertAlmostEqual(weights["379810"], 0.35 * 0.7914726131324314)

        orders = calculate_orders(
            positions={"379810": {"market_value": 791_472}},
            target_weights=weights,
            prices={"379810": 791_472, "446720": 10_000,
                    "453640": 10_000, "0064K0": 10_000},
            open_orders=[],
        )
        self.assertAlmostEqual(
            sum(order["target_weight"] for order in orders),
            0.7914726131324314,
        )
        self.assertAlmostEqual(
            orders[0]["target_value"],
            791_472 * weights["379810"],
        )


class TestRebalanceLogs(unittest.TestCase):
    def test_plan_prints_symbol_code_and_name(self):
        output = StringIO()
        with redirect_stdout(output):
            print_plan(
                "INITIAL PLAN",
                [
                    {
                        "symbol": "379810",
                        "action": "HOLD",
                        "current_weight": 0.35,
                        "target_weight": 0.35,
                        "difference": 0,
                        "qty": 0,
                    }
                ],
            )

        self.assertIn("379810 (KODEX 미국나스닥100)", output.getvalue())


if __name__ == "__main__":
    unittest.main()
