import unittest
from decimal import Decimal
from unittest.mock import patch

import pandas as pd

from main import get_market_prices, make_plan


class TestMarketPrices(unittest.TestCase):
    @patch("main.yf.download")
    def test_uses_latest_available_close(self, download):
        download.return_value = pd.DataFrame(
            {"Close": [101.0, 102.5]},
            index=pd.to_datetime(["2026-12-19 10:00", "2026-12-19 10:01"]),
        )

        self.assertEqual(get_market_prices(("V",)), {"V": 102.5})
        download.assert_called_once_with(
            "V",
            period="1d",
            interval="1m",
            auto_adjust=True,
            progress=False,
        )

    @patch("main.yf.download")
    def test_rejects_missing_price_data(self, download):
        download.return_value = pd.DataFrame()

        with self.assertRaisesRegex(RuntimeError, "no recent prices for V"):
            get_market_prices(("V",))

    @patch("main.get_market_prices", return_value={symbol: 10.0 for symbol in (
        "V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"
    )})
    def test_plan_values_holdings_using_yahoo_prices(self, _get_market_prices):
        class Client:
            def open_orders(self):
                return []

            def holdings(self):
                return [{"symbol": "V", "quantity": 2}]

            def buying_power(self, currency):
                self.currency = currency
                return 0

        client = Client()
        targets = {symbol: 1 / 7 for symbol in (
            "V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"
        )}

        plan, _ = make_plan(client, targets)

        self.assertEqual(plan[0]["current_weight"], 1.0)
        self.assertEqual(plan[0]["price"], 10.0)
        self.assertEqual(plan[0]["action"], "SELL")
        # M7 moves 10% of the invested mix toward the selected allocation.
        self.assertEqual(plan[0]["quantity"], Decimal("0.171428"))
        self.assertAlmostEqual(plan[0]["target_weight"], 0.9142857142857143)

    @patch("main.get_market_prices", return_value={symbol: 10.0 for symbol in (
        "V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"
    )})
    def test_plan_uses_usd_amount_for_fractional_buys(self, _get_market_prices):
        class Client:
            def open_orders(self):
                return []

            def holdings(self):
                return []

            def buying_power(self, currency):
                return 20

        targets = {symbol: 1 / 7 for symbol in (
            "V", "KO", "MMM", "TMO", "KMI", "LIN", "BOXX"
        )}

        plan, _ = make_plan(Client(), targets)

        self.assertEqual(plan[0]["action"], "BUY")
        # An all-cash account bootstraps directly to the selected allocation.
        self.assertEqual(plan[0]["quantity"], Decimal("0"))
        self.assertEqual(plan[0]["order_amount"], Decimal("2.85"))


if __name__ == "__main__":
    unittest.main()
