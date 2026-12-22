import unittest
from decimal import Decimal
from unittest.mock import patch

from toss_client import TossClient


class TestFractionalMarketOrders(unittest.TestCase):
    def setUp(self):
        self.client = TossClient.__new__(TossClient)

    @patch.object(TossClient, "_submit_order", return_value={"orderId": "order-1"})
    def test_fractional_buy_sends_usd_order_amount(self, submit_order):
        self.client.buy_by_amount(
            "AAPL", Decimal("12.50"), client_order_id="order-1"
        )

        submit_order.assert_called_once_with({
            "symbol": "AAPL",
            "side": "BUY",
            "orderType": "MARKET",
            "orderAmount": "12.50",
            "clientOrderId": "order-1",
        })

    @patch.object(TossClient, "sellable_quantity", return_value=Decimal("1"))
    @patch.object(TossClient, "_submit_order", return_value={"orderId": "order-2"})
    def test_fractional_sell_sends_decimal_quantity(self, submit_order, _sellable):
        self.client.sell_by_quantity(
            "AAPL", Decimal("0.123456"), client_order_id="order-2"
        )

        submit_order.assert_called_once_with({
            "symbol": "AAPL",
            "side": "SELL",
            "orderType": "MARKET",
            "quantity": "0.123456",
            "clientOrderId": "order-2",
        })

    def test_rejects_fractional_sell_with_more_than_six_decimal_places(self):
        with self.assertRaisesRegex(ValueError, "Maximum precision is 6 decimal places"):
            self.client.sell_by_quantity("AAPL", Decimal("0.0000001"))

    def test_fractional_buy_must_use_amount(self):
        with self.assertRaisesRegex(ValueError, r"Use buy_by_amount\(\) instead"):
            self.client.buy_by_quantity("AAPL", Decimal("0.5"))

    def test_rejects_zero_order_amount(self):
        with self.assertRaisesRegex(ValueError, "Order amount must be positive"):
            self.client.buy_by_amount("AAPL", Decimal("0"))


if __name__ == "__main__":
    unittest.main()
