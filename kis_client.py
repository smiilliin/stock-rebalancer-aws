"""Small KIS domestic-stock REST client for the QSXI-ISA ETF rebalancer."""

import hashlib
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

MAX_BALANCE_PAGES = 10


class KISClient:
    def __init__(self, token_cache=None):
        self.app_key = os.environ["KIS_APP_KEY"]
        self.app_secret = os.environ["KIS_APP_SECRET"]
        self.account = os.environ["KIS_ACCOUNT"].replace("-", "")
        if len(self.account) != 10:
            raise ValueError(
                "KIS_ACCOUNT must contain the 8-digit account and 2-digit product code"
            )
        self.cano, self.product = self.account[:8], self.account[8:]
        self.env = os.getenv("KIS_ENV", "demo").lower()
        if self.env not in {"demo", "real"}:
            raise ValueError("KIS_ENV must be 'demo' or 'real'")
        self.base_url = (
            "https://openapivts.koreainvestment.com:29443"
            if self.env == "demo"
            else "https://openapi.koreainvestment.com:9443"
        )
        self._token = None
        self._token_expiry = 0
        self._token_cache = token_cache
        self._token_cache_key = hashlib.sha256(
            f"{self.env}:{self.app_key}".encode("utf-8")
        ).hexdigest()
        self._last_request_at = 0.0
        self._request_interval = float(os.getenv("KIS_REQUEST_INTERVAL_SECONDS", "1.0"))

    def _request(
        self,
        method,
        path,
        *,
        tr_id=None,
        tr_cont=None,
        params=None,
        body=None,
        hashkey=False,
        return_tr_cont=False,
    ):
        token = self._access_token()
        headers = {
            "authorization": f"Bearer {token}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "content-type": "application/json; charset=utf-8",
            "custtype": "P",
        }
        if tr_id:
            headers["tr_id"] = tr_id
        if tr_cont:
            headers["tr_cont"] = tr_cont
        payload = json.dumps(body).encode() if body is not None else None
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urlencode(params)
        return self._raw(
            method,
            url,
            headers,
            payload,
            return_tr_cont=return_tr_cont,
        )

    def _raw(
        self,
        method,
        path_or_url,
        headers,
        payload,
        *,
        validate_rt_cd=True,
        return_tr_cont=False,
    ):
        url = (
            path_or_url
            if path_or_url.startswith("https://")
            else self.base_url + path_or_url
        )
        for attempt in range(6):
            wait = self._request_interval - (time.monotonic() - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()
            request = Request(url, data=payload, headers=headers, method=method)
            try:
                with urlopen(request, timeout=20) as response:
                    raw = response.read()
                    response_tr_cont = getattr(response, "headers", {}).get(
                        "tr_cont", ""
                    )
                    try:
                        data = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        if attempt < 5:
                            time.sleep(2**attempt)
                            continue
                        raise RuntimeError(
                            "KIS API returned a non-JSON response"
                        ) from exc
            except HTTPError as exc:
                try:
                    error_data = json.loads(exc.read())
                except (ValueError, OSError):
                    error_data = {}
                if error_data.get("msg_cd") == "EGW00201" and attempt < 5:
                    time.sleep(2**attempt)
                    continue
                code = error_data.get("msg_cd", "")
                message = error_data.get("msg1", "")
                detail = f" ({code}: {message})" if code or message else ""
                raise RuntimeError(
                    f"KIS API request failed: HTTP {exc.code}{detail}"
                ) from exc
            except (URLError, TimeoutError) as exc:
                raise RuntimeError(f"KIS API request failed: {exc}") from exc
            if not validate_rt_cd:
                return (data, response_tr_cont) if return_tr_cont else data
            if data.get("rt_cd") != "0":
                if data.get("msg_cd") == "EGW00201" and attempt < 5:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(
                    f"KIS API error {data.get('msg_cd')}: {data.get('msg1')}"
                )
            return (data, response_tr_cont) if return_tr_cont else data
        raise RuntimeError("KIS API request failed after rate-limit retries")

    def _access_token(self):
        if self._token and time.time() < self._token_expiry:
            return self._token
        if self._token_cache is None:
            self._token, self._token_expiry = self._request_access_token()
        else:
            self._token, self._token_expiry = self._token_cache.get_or_create(
                self._token_cache_key,
                self._request_access_token,
            )
        return self._token

    def _request_access_token(self):
        body = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }
        for attempt in range(6):
            request = Request(
                f"{self.base_url}/oauth2/tokenP",
                data=json.dumps(body).encode(),
                headers={"content-type": "application/json; charset=utf-8"},
                method="POST",
            )
            try:
                with urlopen(request, timeout=20) as response:
                    try:
                        data = json.loads(response.read())
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        if attempt < 5:
                            time.sleep(2**attempt)
                            continue
                        raise RuntimeError(
                            "KIS token endpoint returned a non-JSON response"
                        ) from exc
            except HTTPError as exc:
                if attempt < 5:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(
                    f"KIS token request failed: HTTP {exc.code}"
                ) from exc
            except (URLError, TimeoutError) as exc:
                if attempt < 5:
                    time.sleep(2**attempt)
                    continue
                raise RuntimeError(f"KIS token request failed: {exc}") from exc
            break
        token = data["access_token"]
        expiry = time.time() + int(data.get("expires_in", 86400)) - 60
        return token, expiry

    @staticmethod
    def _first_number(row, names, label):
        for name in names:
            value = row.get(name)
            if value not in (None, ""):
                return float(value)
        raise RuntimeError(f"KIS response did not include a recognized {label} field")

    def latest_price(self, symbol):
        data = self._request(
            "GET",
            "/uapi/etfetn/v1/quotations/inquire-price",
            tr_id="FHPST02400000",
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
        )
        price = self._first_number(data["output"], ("stck_prpr",), "current price")
        if price <= 0:
            raise RuntimeError(f"KIS returned an invalid price for {symbol}")
        return price

    def account_snapshot(self):
        tr_id = "VTTC8434R" if self.env == "demo" else "TTTC8434R"
        holdings = {}
        fk100 = ""
        nk100 = ""
        tr_cont = None

        for page in range(MAX_BALANCE_PAGES):
            data, next_page = self._request(
                "GET",
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                tr_id=tr_id,
                tr_cont=tr_cont,
                return_tr_cont=True,
                params={
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.product,
                    "AFHR_FLPR_YN": "N",
                    "OFL_YN": "",
                    "INQR_DVSN": "02",
                    "UNPR_DVSN": "01",
                    "FUND_STTL_ICLD_YN": "N",
                    "FNCG_AMT_AUTO_RDPT_YN": "N",
                    "PRCS_DVSN": "00",
                    "CTX_AREA_FK100": fk100,
                    "CTX_AREA_NK100": nk100,
                },
            )

            rows = data.get("output1") or []
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                symbol = row.get("pdno")
                if not symbol:
                    continue
                qty = self._first_number(row, ("hldg_qty",), "quantity")
                if qty <= 0:
                    continue
                market_value = self._first_number(row, ("evlu_amt",), "market value")
                holdings[symbol] = {"qty": qty, "market_value": market_value}

            if next_page not in {"M", "F"}:
                return holdings

            fk100 = data.get("ctx_area_fk100", "")
            nk100 = data.get("ctx_area_nk100", "")
            if not fk100 and not nk100:
                raise RuntimeError(
                    "KIS balance response requested continuation without cursors"
                )
            tr_cont = "N"

        raise RuntimeError(f"KIS balance response exceeded {MAX_BALANCE_PAGES} pages")

    def orderable_cash(self, symbol, price):
        if price <= 0:
            raise ValueError("Orderable-cash lookup requires a positive price")
        tr_id = "VTTC8908R" if self.env == "demo" else "TTTC8908R"
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            tr_id=tr_id,
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.product,
                "PDNO": symbol,
                "ORD_UNPR": str(int(price)),
                "ORD_DVSN": "01",
                "CMA_EVLU_AMT_ICLD_YN": "N",
                "OVRS_ICLD_YN": "N",
            },
        )
        return self._first_number(
            data["output"],
            ("nrcvb_buy_amt",),
            "orderable cash",
        )

    def open_orders(self):
        tr_id = "VTTC0084R" if self.env == "demo" else "TTTC0084R"
        data = self._request(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
            tr_id=tr_id,
            params={
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.product,
                "INQR_DVSN_1": "1",
                "INQR_DVSN_2": "0",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        return data.get("output") or []

    def submit_market_order(self, symbol, side, qty):
        if qty <= 0 or int(qty) != qty:
            raise ValueError(
                "KIS domestic orders require a positive whole-share quantity"
            )
        if self.env == "demo":
            tr_id = "VTTC0012U" if side == "BUY" else "VTTC0011U"
        else:
            tr_id = "TTTC0012U" if side == "BUY" else "TTTC0011U"
        body = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.product,
            "PDNO": symbol,
            "ORD_DVSN": "01",
            "ORD_QTY": str(int(qty)),
            "ORD_UNPR": "0",
            "EXCG_ID_DVSN_CD": "KRX",
            "SLL_TYPE": "",
            "CNDT_PRIC": "",
        }
        return self._request(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-cash",
            tr_id=tr_id,
            body=body,
        )
