"""
Minimal REST client for Toss Securities Open API.

Supports:
- OAuth2 Client Credentials
- Holdings
- Buying power
- Sellable quantity
- Open orders
- Market orders
- US fractional amount-based BUY
- US fractional quantity-based SELL

Standard library only.
"""

import json
import os
<<<<<<< HEAD
import time
import uuid

=======
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://openapi.tossinvest.com"


class TossAPIError(RuntimeError):
    pass


class TossClient:

    def __init__(self):

        self.client_id = os.environ["TOSS_CLIENT_ID"]
        self.client_secret = os.environ["TOSS_CLIENT_SECRET"]
        self.account_seq = os.environ["TOSS_ACCOUNT_SEQ"]

        if not self.account_seq.isdigit():
            raise ValueError("TOSS_ACCOUNT_SEQ must be numeric.")

        self._token = None
        self._token_expires_at = 0

    # --------------------------------------------------
    # HTTP
    # --------------------------------------------------

    def _decode(self, request: Request) -> dict:

        try:

            with urlopen(request, timeout=30) as response:

                raw = response.read()
                payload = json.loads(raw)

        except HTTPError as exc:

            raw = exc.read().decode("utf-8", "replace")

            try:
                detail = json.loads(raw)
            except json.JSONDecodeError:
                detail = raw

            raise TossAPIError(f"HTTP {exc.code}: {detail}") from exc

        except URLError as exc:

            raise TossAPIError(f"Network error: {exc}") from exc

        if not isinstance(payload, dict):
            raise TossAPIError("Unexpected API response type.")

        if "error" in payload:

            raise TossAPIError(f"Toss API error: {payload['error']}")

        return payload

    # --------------------------------------------------
    # Authentication
    # --------------------------------------------------

    def _access_token(self) -> str:

        if self._token and time.time() < self._token_expires_at - 60:
            return self._token

        body = urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }
        ).encode()

        request = Request(
            f"{BASE_URL}/oauth2/token",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )

        payload = self._decode(request)

        token = payload.get("access_token")

        if not token:
            raise TossAPIError("Missing access_token.")

        self._token = token

        expires_in = int(payload.get("expires_in", 3600))

        self._token_expires_at = time.time() + expires_in

        return self._token

    # --------------------------------------------------
    # Generic Request
    # --------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params=None,
        body=None,
        account=True,
    ) -> dict:

        url = f"{BASE_URL}{path}"

        if params:
            url += "?" + urlencode(params)

        headers = {
            "Authorization": f"Bearer {self._access_token()}",
            "Accept": "application/json",
        }

        if account:

            headers["X-Tossinvest-Account"] = self.account_seq

        data = None

        if body is not None:

            headers["Content-Type"] = "application/json"

            data = json.dumps(body, default=str).encode()

        request = Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )

        return self._decode(request)

    # --------------------------------------------------
    # Response Helpers
    # --------------------------------------------------

    @staticmethod
    def _result(payload):

        if "result" not in payload:
            raise TossAPIError("Response does not contain result.")

        return payload["result"]

    @staticmethod
    def _decimal(value) -> Decimal:

        try:
            return Decimal(str(value or "0"))

        except InvalidOperation as exc:

            raise TossAPIError(f"Invalid decimal value: {value}") from exc

    # --------------------------------------------------
    # Holdings
    # --------------------------------------------------

    def holdings(self) -> list[dict]:

        result = self._result(
            self._request(
                "GET",
                "/api/v1/holdings",
            )
        )

        rows = result.get("items")

        if not isinstance(rows, list):
            raise TossAPIError("Expected result.items.")

        parsed = []

        for row in rows:

            symbol = row.get("symbol")

            if not symbol:
                continue

            currency = row.get("currency")

            # This client is configured for US stocks.
            if currency != "USD":
                raise TossAPIError(f"Non-USD holding: {symbol} ({currency})")

            parsed.append(
                {
                    "symbol": symbol,
                    "name": row.get("name"),
                    "quantity": self._decimal(row.get("quantity")),
                    "last_price": self._decimal(row.get("lastPrice")),
                    "average_purchase_price": self._decimal(
                        row.get("averagePurchasePrice")
                    ),
                }
            )

        return parsed

    # --------------------------------------------------
    # Buying Power
    # --------------------------------------------------

    def buying_power(
        self,
        currency: str = "USD",
    ) -> Decimal:

        if currency not in {"USD", "KRW"}:
            raise ValueError("Invalid currency.")

        result = self._result(
            self._request(
                "GET",
                "/api/v1/buying-power",
                params={
                    "currency": currency,
                },
            )
        )

        return self._decimal(result["cashBuyingPower"])

    # --------------------------------------------------
    # Sellable Quantity
    # --------------------------------------------------

    def sellable_quantity(
        self,
        symbol: str,
    ) -> Decimal:

        result = self._result(
            self._request(
                "GET",
                "/api/v1/sellable-quantity",
                params={
                    "symbol": symbol,
                },
            )
        )

        # Keep the raw response structure visible
        # until the exact field is confirmed.
        value = result.get("sellableQuantity")

        if value is None:
            raise TossAPIError(f"Unexpected sellable quantity response: {result}")

        return self._decimal(value)

    # --------------------------------------------------
    # Open Orders
    # --------------------------------------------------

    def open_orders(self) -> list[dict]:

        result = self._result(
            self._request(
                "GET",
                "/api/v1/orders",
                params={
                    "status": "OPEN",
                },
            )
        )

        rows = result.get("orders")

        if not isinstance(rows, list):
            raise TossAPIError(f"Unexpected orders response: {result}")

        return rows

<<<<<<< HEAD
    # --------------------------------------------------
    # Order Validation
    # --------------------------------------------------

    @staticmethod
    def _validate_symbol(symbol):

        if not symbol:
            raise ValueError("Symbol is required.")

    @staticmethod
    def _validate_amount(amount: Decimal):

        if amount <= 0:
            raise ValueError("Order amount must be positive.")

    @staticmethod
    def _validate_quantity(quantity: Decimal):

        if quantity <= 0:
            raise ValueError("Quantity must be positive.")

        if quantity.as_tuple().exponent < -6:
            raise ValueError("Maximum precision is 6 decimal places.")

    # --------------------------------------------------
    # Order Submission
    # --------------------------------------------------

    def _submit_order(self, body: dict) -> dict:

        result = self._result(
            self._request(
                "POST",
                "/api/v1/orders",
                body=body,
            )
        )

        print(
            "Order accepted (not necessarily filled):",
            result,
        )

        return result

    # --------------------------------------------------
    # Market BUY by Amount
    # --------------------------------------------------

    def buy_by_amount(
        self,
        symbol: str,
        amount: Decimal,
        client_order_id: str | None = None,
    ) -> dict:

        self._validate_symbol(symbol)
        self._validate_amount(amount)

        body = {
            "symbol": symbol,
            "side": "BUY",
            "orderType": "MARKET",
            "orderAmount": str(amount),
            "clientOrderId": (client_order_id or str(uuid.uuid4())),
        }

        return self._submit_order(body)

    # --------------------------------------------------
    # Market BUY by Whole Shares
    # --------------------------------------------------

    def buy_by_quantity(
        self,
        symbol: str,
        quantity: Decimal,
        client_order_id: str | None = None,
    ) -> dict:

        self._validate_symbol(symbol)
        self._validate_quantity(quantity)

        if quantity != quantity.to_integral_value():
            raise ValueError(
                "Fractional BUY is not supported by quantity. "
                "Use buy_by_amount() instead."
            )

        body = {
            "symbol": symbol,
            "side": "BUY",
            "orderType": "MARKET",
            "quantity": str(quantity),
            "clientOrderId": (client_order_id or str(uuid.uuid4())),
        }

        return self._submit_order(body)

    # --------------------------------------------------
    # Market SELL by Quantity
    # --------------------------------------------------

    def sell_by_quantity(
        self,
        symbol: str,
        quantity: Decimal,
        client_order_id: str | None = None,
    ) -> dict:

        self._validate_symbol(symbol)
        self._validate_quantity(quantity)

        available = self.sellable_quantity(symbol)

        if quantity > available:
            raise ValueError(
                f"Insufficient sellable quantity: " f"{quantity} > {available}"
            )

        body = {
            "symbol": symbol,
            "side": "SELL",
            "orderType": "MARKET",
            "quantity": str(quantity),
            "clientOrderId": (client_order_id or str(uuid.uuid4())),
        }

        return self._submit_order(body)
=======
    def create_market_order(
        self,
        symbol: str,
        side: str,
        client_order_id: str,
        *,
        quantity: Decimal | int | float | None = None,
        order_amount: Decimal | int | float | None = None,
    ) -> dict:
        if side not in {"BUY", "SELL"}:
            raise ValueError("Market order side must be BUY or SELL")
        if (quantity is None) == (order_amount is None):
            raise ValueError("Market order requires exactly one of quantity or order_amount")
        if order_amount is not None and side != "BUY":
            raise ValueError("Amount-based fractional market orders are BUY-only")

        value = quantity if quantity is not None else order_amount
        try:
            decimal_value = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError("Market order quantity or amount must be a decimal") from exc
        if not decimal_value.is_finite() or decimal_value <= 0:
            raise ValueError("Market order quantity or amount must be positive and finite")
        if (
            quantity is not None
            and side == "BUY"
            and decimal_value != decimal_value.to_integral_value()
        ):
            raise ValueError("Fractional BUY orders must use order_amount")
        fractional_places = max(
            0, -decimal_value.normalize().as_tuple().exponent
        )
        if quantity is not None and fractional_places > 6:
            raise ValueError("Fractional share quantity supports at most 6 decimal places")

        decimal_string = format(decimal_value, "f")
        if "." in decimal_string:
            decimal_string = decimal_string.rstrip("0").rstrip(".")
        order = {
            "symbol": symbol,
            "side": side,
            "orderType": "MARKET",
            "clientOrderId": client_order_id,
        }
        if quantity is not None:
            order["quantity"] = decimal_string
        else:
            order["orderAmount"] = decimal_string
        payload = self._result(
            self._request("POST", "/api/v1/orders", account=True, body=order)
        )
        print(f"{side} order accepted (not necessarily filled): {payload}")
        return payload
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c
