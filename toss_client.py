"""Minimal REST client for the official Toss Securities Open API."""

import json
import os
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE_URL = "https://openapi.tossinvest.com"


class TossClient:
    def __init__(self):
        self.client_id = os.environ["TOSS_CLIENT_ID"]
        self.client_secret = os.environ["TOSS_CLIENT_SECRET"]
        self.account_seq = os.environ["TOSS_ACCOUNT_SEQ"]
        if not self.account_seq.isdigit():
            raise ValueError("TOSS_ACCOUNT_SEQ must be the numeric accountSeq from GET /api/v1/accounts")
        self._token = None

    def _decode(self, request: Request) -> dict:
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except (HTTPError, URLError) as exc:
            detail = exc.read().decode("utf-8", "replace") if isinstance(exc, HTTPError) else str(exc)
            raise RuntimeError(f"Toss API request failed: {detail}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Toss API returned an unexpected response")
        if "error" in payload:
            raise RuntimeError(f"Toss API error: {payload['error']}")
        return payload

    def _access_token(self) -> str:
        if self._token:
            return self._token
        body = urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                          "client_secret": self.client_secret}).encode()
        request = Request(f"{BASE_URL}/oauth2/token", data=body,
                          headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        payload = self._decode(request)
        self._token = payload.get("access_token") or payload.get("result", {}).get("access_token")
        if not self._token:
            raise RuntimeError("Toss token response did not contain access_token")
        return self._token

    def _request(self, method: str, path: str, *, params=None, body=None, account=False) -> dict:
        url = f"{BASE_URL}{path}"
        if params:
            url += "?" + urlencode(params)
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if account:
            headers["X-Tossinvest-Account"] = self.account_seq
        return self._decode(Request(url, data=data, headers=headers, method=method))

    @staticmethod
    def _result(payload):
        result = payload.get("result")
        if result is None:
            raise RuntimeError("Toss API response did not contain result")
        return result

    def holdings(self) -> list[dict]:
        result = self._result(self._request("GET", "/api/v1/holdings", account=True))
        rows = result.get("holdings") if isinstance(result, dict) else result
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected holdings response; expected result.holdings")
        parsed = []
        for row in rows:
            symbol = row.get("symbol")
            if not symbol:
                continue
            currency = row.get("currency", "USD")
            if currency != "USD":
                raise RuntimeError(f"Non-USD holding {symbol} ({currency}); refusing to rebalance")
            quantity = float(row.get("quantity", row.get("holdingQuantity", 0)))
            parsed.append({"symbol": symbol, "quantity": quantity})
        return parsed

    def buying_power(self, currency: str) -> float:
        result = self._result(self._request("GET", "/api/v1/buying-power",
                                            params={"currency": currency}, account=True))
        if isinstance(result, dict):
            for key in ("buyingPower", "amount", "availableAmount"):
                if key in result:
                    value = float(result[key])
                    if value >= 0:
                        return value
        raise RuntimeError(f"Unexpected buying-power response: {result}")

    def open_orders(self) -> list[dict]:
        result = self._result(self._request("GET", "/api/v1/orders",
                                            params={"status": "OPEN"}, account=True))
        rows = result.get("orders") if isinstance(result, dict) else result
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected open-orders response")
        return rows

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
