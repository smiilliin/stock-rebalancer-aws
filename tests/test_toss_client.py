import unittest
from unittest.mock import patch

from toss_client import TossClient


class TestFractionalMarketOrders(unittest.TestCase):
    def setUp(self):
        self.client = TossClient.__new__(TossClient)

    @patch.object(TossClient, "_request", return_value={"result": {"orderId": "order-1"}})
    def test_fractional_buy_sends_usd_order_amount(self, request):
        self.client.create_market_order(
            "AAPL", "BUY", "order-1", order_amount=12.5
        )

        request.assert_called_once_with(
            "POST",
            "/api/v1/orders",
            account=True,
            body={
                "symbol": "AAPL",
                "side": "BUY",
                "orderType": "MARKET",
                "clientOrderId": "order-1",
                "orderAmount": "12.5",
            },
        )

    @patch.object(TossClient, "_request", return_value={"result": {"orderId": "order-2"}})
    def test_fractional_sell_sends_decimal_quantity(self, request):
        self.client.create_market_order(
            "AAPL", "SELL", "order-2", quantity=0.123456
        )

        request.assert_called_once_with(
            "POST",
            "/api/v1/orders",
            account=True,
            body={
                "symbol": "AAPL",
                "side": "SELL",
                "orderType": "MARKET",
                "clientOrderId": "order-2",
                "quantity": "0.123456",
            },
        )

    def test_rejects_fractional_sell_with_more_than_six_decimal_places(self):
        with self.assertRaisesRegex(ValueError, "at most 6 decimal places"):
            self.client.create_market_order(
                "AAPL", "SELL", "order-3", quantity=0.0000001
            )

    def test_rejects_amount_based_sell(self):
        with self.assertRaisesRegex(ValueError, "BUY-only"):
            self.client.create_market_order(
                "AAPL", "SELL", "order-4", order_amount=10
            )

    def test_fractional_buy_must_use_amount(self):
        with self.assertRaisesRegex(ValueError, "must use order_amount"):
            self.client.create_market_order(
                "AAPL", "BUY", "order-5", quantity=0.5
            )


if __name__ == "__main__":
    unittest.main()
