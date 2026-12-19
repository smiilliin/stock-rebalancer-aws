"""Minimal REST client for the official Toss Securities Open API."""

import json
import os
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

    def prices(self, symbols: tuple[str, ...]) -> dict[str, float]:
        result = self._result(self._request("GET", "/api/v1/prices", params={"symbols": ",".join(symbols)}))
        rows = result if isinstance(result, list) else [result]
        parsed = {row["symbol"]: float(row["lastPrice"]) for row in rows}
        missing = set(symbols) - set(parsed)
        if missing or any(value <= 0 for value in parsed.values()):
            raise RuntimeError(f"Missing or invalid Toss prices: {sorted(missing)}")
        return parsed

    def daily_closes(self, symbol: str, count: int = 200):
        result = self._result(self._request("GET", "/api/v1/candles", params={
            "symbol": symbol, "interval": "1d", "count": min(count, 200), "adjusted": "true"}))
        candles = result.get("candles", []) if isinstance(result, dict) else []
        if not candles:
            raise RuntimeError(f"No daily candles returned for {symbol}")
        import pandas as pd
        series = pd.Series(
            [float(row["closePrice"]) for row in candles],
            index=pd.to_datetime([row["timestamp"] for row in candles], utc=True),
            name=symbol,
        )
        return series[~series.index.duplicated(keep="last")].sort_index()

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
            market_value = row.get("marketValue", row.get("evaluationAmount"))
            if market_value is None:
                price = row.get("lastPrice", row.get("currentPrice"))
                if price is None:
                    raise RuntimeError(f"No valuation available for holding {symbol}")
                market_value = quantity * float(price)
            parsed.append({"symbol": symbol, "quantity": quantity, "market_value": float(market_value)})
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

    def create_market_order(self, symbol: str, side: str, quantity: int, client_order_id: str) -> dict:
        if side not in {"BUY", "SELL"} or quantity <= 0:
            raise ValueError("Market order requires BUY/SELL and positive whole-share quantity")
        payload = self._result(self._request("POST", "/api/v1/orders", account=True, body={
            "symbol": symbol, "side": side, "orderType": "MARKET", "quantity": str(quantity),
            "timeInForce": "DAY", "clientOrderId": client_order_id,
        }))
        print(f"{side} order accepted (not necessarily filled): {payload}")
        return payload
