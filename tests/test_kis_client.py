import unittest
from decimal import Decimal
from unittest.mock import patch

from kis_client import KISClient


class _FakeResponse:
    def __init__(self, payload: bytes, headers=None):
        self._payload = payload
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._payload


class TestKISClientRaw(unittest.TestCase):
    def setUp(self):
        self.client = object.__new__(KISClient)
        self.client.base_url = "https://example.test"
        self.client._request_interval = 0.0
        self.client._last_request_at = 0.0

    def test_hash_response_without_rt_cd_is_allowed_when_requested(self):
        with patch("kis_client.urlopen", return_value=_FakeResponse(b'{"HASH":"abc123"}')):
            data = self.client._raw(
                "POST",
                "/uapi/hashkey",
                {"content-type": "application/json"},
                b"{}",
                validate_rt_cd=False,
            )
        self.assertEqual(data["HASH"], "abc123")

    def test_missing_rt_cd_still_fails_for_normal_api_requests(self):
        with patch("kis_client.urlopen", return_value=_FakeResponse(b'{"HASH":"abc123"}')):
            with self.assertRaises(RuntimeError):
                self.client._raw(
                    "POST",
                    "/uapi/domestic-stock/v1/trading/order-cash",
                    {"content-type": "application/json"},
                    b"{}",
                )

    def test_returns_response_continuation_header_when_requested(self):
        response = _FakeResponse(
            b'{"rt_cd":"0","output1":[]}',
            headers={"tr_cont": "M"},
        )
        with patch("kis_client.urlopen", return_value=response):
            data, tr_cont = self.client._raw(
                "GET",
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                {"content-type": "application/json"},
                None,
                return_tr_cont=True,
            )

        self.assertEqual(data["rt_cd"], "0")
        self.assertEqual(tr_cont, "M")

    def test_retries_empty_success_response(self):
        responses = [
            _FakeResponse(b""),
            _FakeResponse(b'{"rt_cd":"0","output":{}}'),
        ]
        with patch("kis_client.urlopen", side_effect=responses):
            with patch("kis_client.time.sleep"):
                data = self.client._raw(
                    "POST",
                    "/uapi/domestic-stock/v1/trading/order-cash",
                    {"content-type": "application/json"},
                    b"{}",
                )
        self.assertEqual(data["rt_cd"], "0")

    def test_empty_success_response_exhaustion_is_explicit(self):
        with patch(
            "kis_client.urlopen",
            return_value=_FakeResponse(b""),
        ):
            with patch("kis_client.time.sleep"):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "non-JSON response",
                ):
                    self.client._raw(
                        "POST",
                        "/uapi/domestic-stock/v1/trading/order-cash",
                        {"content-type": "application/json"},
                        b"{}",
                    )

    def test_market_sell_uses_order_endpoint_without_hashkey(self):
        client = object.__new__(KISClient)
        client.base_url = "https://example.test"
        client.app_key = "key"
        client.app_secret = "secret"
        client.account = "1234567801"
        client.cano = "12345678"
        client.product = "01"
        client.env = "real"
        client._token = "token"
        client._token_expiry = 4102444800
        client._request_interval = 0.0
        client._last_request_at = 0.0

        captured = {}

        def fake_urlopen(request, timeout):
            captured["request"] = request
            return _FakeResponse(b'{"rt_cd":"0","output":{"odno":"123"}}')

        with patch("kis_client.urlopen", side_effect=fake_urlopen):
            result = client.submit_market_order("446720", "SELL", 2)

        request = captured["request"]
        headers = {name.lower(): value for name, value in request.headers.items()}
        self.assertEqual(
            request.full_url,
            "https://example.test/uapi/domestic-stock/v1/trading/order-cash",
        )
        self.assertEqual(headers["custtype"], "P")
        self.assertEqual(headers["tr_id"], "TTTC0011U")
        self.assertNotIn("hashkey", headers)
        self.assertEqual(result["output"]["odno"], "123")


class TestKISClientAccessToken(unittest.TestCase):
    def test_reuses_token_from_shared_cache(self):
        class FakeTokenCache:
            def __init__(self):
                self.calls = 0

            def get_or_create(self, cache_key, create_token):
                self.calls += 1
                self.cache_key = cache_key
                return "cached-token", 4102444800

        client = object.__new__(KISClient)
        client._token = None
        client._token_expiry = 0
        client._token_cache = FakeTokenCache()
        client._token_cache_key = "hashed-key"

        self.assertEqual(client._access_token(), "cached-token")
        self.assertEqual(client._access_token(), "cached-token")
        self.assertEqual(client._token_cache.calls, 1)
        self.assertEqual(client._token_cache.cache_key, "hashed-key")

    def test_empty_token_response_is_explicit(self):
        client = object.__new__(KISClient)
        client._token = None
        client._token_cache = None
        client.base_url = "https://example.test"
        client.app_key = "key"
        client.app_secret = "secret"

        with patch(
            "kis_client.urlopen",
            return_value=_FakeResponse(b""),
        ):
            with patch("kis_client.time.sleep"):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "token endpoint returned a non-JSON response",
                ):
                    client._access_token()


class TestDynamoDBTokenCache(unittest.TestCase):
    class _ConditionalCheckFailed(Exception):
        response = {
            "Error": {"Code": "ConditionalCheckFailedException"},
        }

    class _FakeTable:
        def __init__(self):
            from types import SimpleNamespace

            self.item = None
            self.put_calls = []
            self.meta = SimpleNamespace(
                client=SimpleNamespace(
                    exceptions=SimpleNamespace(
                        ConditionalCheckFailedException=(
                            TestDynamoDBTokenCache._ConditionalCheckFailed
                        )
                    )
                )
            )

        def get_item(self, **kwargs):
            return {"Item": self.item} if self.item else {}

        def put_item(self, **kwargs):
            self.put_calls.append(kwargs)
            condition = kwargs.get("ConditionExpression", "")
            values = kwargs.get("ExpressionAttributeValues", {})
            if condition.startswith("attribute_not_exists(portfolio_id)"):
                now = values[":now"]
                if (
                    self.item
                    and "lock_expires_at" in self.item
                    and self.item["lock_expires_at"] >= now
                ):
                    raise TestDynamoDBTokenCache._ConditionalCheckFailed()
            elif condition == "lock_id = :lock_id":
                if not self.item or self.item.get("lock_id") != values[":lock_id"]:
                    raise TestDynamoDBTokenCache._ConditionalCheckFailed()
            self.item = kwargs["Item"]

    def test_persists_and_reuses_token_until_expiry(self):
        from lambda_function import DynamoDBTokenCache

        table = self._FakeTable()
        cache = DynamoDBTokenCache(table)
        issued = []

        def create_token():
            issued.append("token")
            return "shared-token", 4102444800

        first = cache.get_or_create("hashed-app-environment", create_token)
        second = cache.get_or_create("hashed-app-environment", create_token)

        self.assertEqual(first, ("shared-token", 4102444800.0))
        self.assertEqual(second, first)
        self.assertEqual(issued, ["token"])
        self.assertEqual(
            table.item["portfolio_id"],
            "kis-token:hashed-app-environment",
        )
        self.assertIsInstance(table.item["expires_at"], Decimal)
        lock_write = table.put_calls[0]
        self.assertIsInstance(lock_write["Item"]["lock_expires_at"], Decimal)
        self.assertIsInstance(
            lock_write["ExpressionAttributeValues"][":now"],
            Decimal,
        )

    def test_replaces_expired_token(self):
        from lambda_function import DynamoDBTokenCache

        table = self._FakeTable()
        table.item = {
            "portfolio_id": "kis-token:hashed-app-environment",
            "access_token": "expired-token",
            "expires_at": 1,
        }
        cache = DynamoDBTokenCache(table)

        token = cache.get_or_create(
            "hashed-app-environment",
            lambda: ("refreshed-token", 4102444800),
        )

        self.assertEqual(token, ("refreshed-token", 4102444800.0))
        self.assertEqual(table.item["access_token"], "refreshed-token")


class TestKISClientOrderableCash(unittest.TestCase):
    def test_reads_orderable_amount(self):
        client = object.__new__(KISClient)
        client.env = "real"
        client.cano = "12345678"
        client.product = "01"
        captured = {}

        def fake_request(*args, **kwargs):
            captured.update(kwargs)
            return {"output": {"nrcvb_buy_amt": "170000"}}

        client._request = fake_request

        self.assertEqual(client.orderable_cash("379810", 15000), 170000)
        self.assertEqual(captured["params"]["ORD_UNPR"], "15000")
        self.assertEqual(captured["params"]["ORD_DVSN"], "01")

    def test_requires_official_no_credit_orderable_amount_field(self):
        client = object.__new__(KISClient)
        client.env = "real"
        client.cano = "12345678"
        client.product = "01"
        client._request = lambda *args, **kwargs: {
            "output": {"ord_psbl_cash": "170000"}
        }

        with self.assertRaisesRegex(RuntimeError, "recognized orderable cash"):
            client.orderable_cash("379810", 15000)

    def test_rejects_non_positive_price(self):
        client = object.__new__(KISClient)

        with self.assertRaisesRegex(ValueError, "positive price"):
            client.orderable_cash("379810", 0)


class TestKISClientMarketCharts(unittest.TestCase):
    def test_reads_and_paginates_intraday_chart_rows(self):
        client = object.__new__(KISClient)
        calls = []
        responses = [
            {
                "output2": [
                    {"stck_cntg_hour": "090200", "stck_prpr": "102"},
                    {"stck_cntg_hour": "090100", "stck_prpr": "101"},
                ]
            },
            {"output2": [{"stck_cntg_hour": "090000", "stck_prpr": "100"}]},
        ]

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return responses.pop(0)

        client._request = fake_request
        bars = client.intraday_bars("005930", "090000", "090200")

        self.assertEqual(
            bars,
            [
                {"time": "090000", "close": 100.0},
                {"time": "090100", "close": 101.0},
                {"time": "090200", "close": 102.0},
            ],
        )
        self.assertEqual(calls[0][1], "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice")
        self.assertEqual(calls[0][2]["tr_id"], "FHKST03010200")
        self.assertEqual(calls[1][2]["params"]["FID_INPUT_HOUR_1"], "090000")

    def test_includes_the_last_bar_before_requested_window(self):
        client = object.__new__(KISClient)
        client._request = lambda *args, **kwargs: {
            "output2": [
                {"stck_cntg_hour": "103800", "stck_prpr": "103"},
                {"stck_cntg_hour": "103700", "stck_prpr": "102"},
                {"stck_cntg_hour": "103600", "stck_prpr": "101"},
                {"stck_cntg_hour": "103500", "stck_prpr": "100"},
            ]
        }

        bars = client.intraday_bars("005930", "103600", "103800")

        self.assertEqual(
            [bar["time"] for bar in bars],
            ["103500", "103600", "103700", "103800"],
        )

    def test_reads_daily_closes_from_adjusted_daily_chart(self):
        client = object.__new__(KISClient)
        captured = {}

        def fake_request(method, path, **kwargs):
            captured.update(path=path, kwargs=kwargs)
            return {
                "output2": [
                    {"stck_bsop_date": "20261207", "stck_clpr": "110"},
                    {"stck_bsop_date": "20261204", "stck_clpr": "100"},
                ]
            }

        client._request = fake_request
        closes = client.daily_closes("005930", "20261201", "20261207")

        self.assertEqual(closes, {"20261207": 110.0, "20261204": 100.0})
        self.assertEqual(
            captured["path"],
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
        )
        self.assertEqual(captured["kwargs"]["tr_id"], "FHKST03010100")
        self.assertEqual(
            captured["kwargs"]["params"]["FID_ORG_ADJ_PRC"],
            "0",
        )


class TestKISClientBalancePagination(unittest.TestCase):
    def test_reads_all_balance_pages_using_official_cursor_fields(self):
        client = object.__new__(KISClient)
        client.env = "real"
        client.cano = "12345678"
        client.product = "01"
        calls = []
        responses = [
            (
                {
                    "output1": [
                        {
                            "pdno": "005930",
                            "prdt_name": "삼성전자",
                            "hldg_qty": "2",
                            "evlu_amt": "100",
                        }
                    ],
                    "ctx_area_fk100": "FK",
                    "ctx_area_nk100": "NK",
                },
                "M",
            ),
            (
                {
                    "output1": [
                        {"pdno": "000660", "hldg_qty": "1", "evlu_amt": "200"}
                    ],
                    "ctx_area_fk100": "",
                    "ctx_area_nk100": "",
                },
                "D",
            ),
        ]

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return responses.pop(0)

        client._request = fake_request
        holdings = client.account_snapshot()

        self.assertEqual(
            set(holdings),
            {"005930", "000660"},
        )
        self.assertEqual(holdings["005930"]["name"], "삼성전자")
        self.assertEqual(holdings["000660"]["name"], "000660")
        self.assertEqual(calls[1][2]["tr_cont"], "N")
        self.assertEqual(calls[1][2]["params"]["CTX_AREA_FK100"], "FK")
        self.assertEqual(calls[1][2]["params"]["CTX_AREA_NK100"], "NK")


if __name__ == "__main__":
    unittest.main()
