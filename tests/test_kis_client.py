import unittest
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
    def test_empty_token_response_is_explicit(self):
        client = object.__new__(KISClient)
        client._token = None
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
                        {"pdno": "005930", "hldg_qty": "2", "evlu_amt": "100"}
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
        self.assertEqual(calls[1][2]["tr_cont"], "N")
        self.assertEqual(calls[1][2]["params"]["CTX_AREA_FK100"], "FK")
        self.assertEqual(calls[1][2]["params"]["CTX_AREA_NK100"], "NK")


if __name__ == "__main__":
    unittest.main()
