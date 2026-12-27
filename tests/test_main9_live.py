import json
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import exchange_calendars as xc
import numpy as np
import pandas as pd

import main9_plan.online as online
from main9_plan.broker import Reader, balances, positions, snapshot
from main9_plan.market import boundary, extend
from main9_plan.model import RISK

ROOT = Path(__file__).resolve().parents[1]
MARKET = ROOT / "examples" / "market.json"


class FakeReader:
    account = "mock-account"

    def __init__(self, *, order=None, unknown=False, quotes=None):
        holdings = [{"symbol": "BOXX", "quantity": "2", "currency": "USD",
                     "marketCountry": "US"}]
        if unknown:
            holdings.append({"symbol": "MMM", "quantity": "1", "currency": "USD",
                             "marketCountry": "US"})
        self.holdings = {"items": holdings, "hasNext": False}
        self.order = order
        stamp = "2026-12-24T19:59:00+00:00"
        self.quotes = quotes if quotes is not None else [
            {"symbol": symbol, "currency": "USD", "timestamp": stamp, "lastPrice": "100"}
            for symbol in RISK + ["BOXX"]
        ]

    def get(self, route, **params):
        if route == "holdings":
            return self.holdings
        if route == "orders":
            return {"orders": self.order or [], "hasNext": False}
        if route == "conditional-orders":
            return {"conditionalOrders": [], "hasNext": False}
        if route == "buying-power":
            return {"currency": "USD", "cashBuyingPower": "100"}
        if route == "sellable-quantity":
            return {"sellableQuantity": "1.5"}
        if route == "prices":
            return self.quotes
        raise AssertionError(f"unexpected read route: {route}")


class TestBrokerReadOnly(unittest.TestCase):
    def test_unknown_holding_stops_with_symbol(self):
        with self.assertRaisesRegex(ValueError, "MMM"):
            positions(FakeReader(unknown=True))

    def test_pending_orders_stop_account_snapshot(self):
        with self.assertRaisesRegex(ValueError, "pending"):
            balances(FakeReader(order=[{"status": "OPEN"}]))

    def test_usd_cash_is_separate_from_boxx_shares(self):
        reader = FakeReader()
        account = snapshot(
            reader,
            lambda: datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc),
            "2026-12-24",
            datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc),
            balances(reader),
        )
        cash, assets, nav = account
        self.assertEqual(cash, 100)
        self.assertEqual(assets["BOXX"], (100, 2, 1.5))
        self.assertEqual(nav, 300)

    def test_missing_or_stale_quotes_block_snapshot(self):
        now = lambda: datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)
        opening = datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "incomplete prices"):
            snapshot(FakeReader(quotes=FakeReader().quotes[:-1]), now,
                     "2026-12-24", opening, balances(FakeReader()))
        stale = [
            {**row, "timestamp": "2026-12-24T19:00:00+00:00"}
            for row in FakeReader().quotes
        ]
        with self.assertRaisesRegex(ValueError, "stale price"):
            snapshot(FakeReader(quotes=stale), now, "2026-12-24", opening,
                     balances(FakeReader()))

    def test_reader_only_posts_oauth_and_rejects_unknown_routes(self):
        class Opener:
            def __init__(self):
                self.requests = []

            def open(self, request, timeout):
                self.requests.append(request)
                payload = ({"access_token": "mock-token"}
                           if request.full_url.endswith("/oauth2/token")
                           else {"result": []})
                return BytesIO(json.dumps(payload).encode())

        opener = Opener()
        reader = Reader(
            environ={
                "TOSS_ACCOUNT_SEQ": "1",
                "TOSS_CLIENT_ID": "mock-id",
                "TOSS_CLIENT_SECRET": "mock-secret",
            },
            opener=opener,
        )
        reader.get("prices", symbols="V,KO")
        with self.assertRaisesRegex(ValueError, "unsupported read"):
            reader.get("create-order", symbol="V")
        self.assertEqual([request.get_method() for request in opener.requests],
                         ["POST", "GET"])
        self.assertTrue(opener.requests[0].full_url.endswith("/oauth2/token"))
        self.assertTrue(opener.requests[1].full_url.startswith(
            "https://openapi.tossinvest.com/api/v1/prices?"
        ))


class TestMarketCalendarAndRecovery(unittest.TestCase):
    def test_holiday_dst_and_early_close(self):
        cal, opening, _ = boundary(datetime(2026, 3, 9, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(opening, pd.Timestamp("2026-03-09 13:30", tz="UTC"))
        self.assertEqual(cal.session_open("2026-03-06"),
                         pd.Timestamp("2026-03-06 14:30", tz="UTC"))
        with self.assertRaisesRegex(ValueError, "NYSE closed"):
            boundary(datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, "waiting for daily close"):
            boundary(datetime(2026, 11, 27, 18, 20, tzinfo=timezone.utc))
        _, _, last = boundary(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))
        self.assertEqual(str(last.date()), "2026-11-27")

    def test_market_extension_recovers_every_missed_session(self):
        cal = xc.get_calendar("XNYS", start="2017-01-01", end="2021-12-31")
        first = pd.Timestamp("2019-01-02")
        last = pd.Timestamp("2019-01-07")
        estimated = []

        def provider(index):
            days = index.values.astype("datetime64[D]").astype(int)
            values = 100 * np.exp(
                0.01 * np.sin(days[:, None] * 0.2 + np.arange(len(RISK)))
            )
            return pd.DataFrame(values, index=index, columns=RISK)

        def fake_estimate(sample):
            estimated.append(sample.index[-1])
            return {
                "window": 252,
                "through": str(sample.index[-1].date()),
                "mu": [0.03] * len(RISK),
                "cov": np.eye(len(RISK)).tolist(),
            }

        with patch("main9_plan.market.estimate", side_effect=fake_estimate):
            data = extend(cal, first, None, provider)
            data = extend(cal, last, data, provider)

        self.assertEqual(data["sessions"],
                         ["2019-01-02", "2019-01-03", "2019-01-04", "2019-01-07"])
        self.assertEqual(list(data["markets"]), ["2019-01-02"])
        self.assertEqual(len(estimated), 1)


class TestOnlineState(unittest.TestCase):
    def test_unknown_holdings_abort_before_creating_live_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "main9"
            with self.assertRaisesRegex(ValueError, "MMM"):
                online.execute(state_dir, FakeReader(unknown=True), lambda: None)
            self.assertFalse(state_dir.exists())

    def test_duplicate_and_gap_recovery_are_idempotent(self):
        full = json.loads(MARKET.read_text(encoding="utf-8-sig"))
        cal = xc.get_calendar("XNYS", start="2018-12-01", end="2019-03-31")
        today = ["2019-01-02"]

        def clock():
            return datetime.fromisoformat(today[0] + "T22:00:00+00:00")

        def session_boundary(now):
            day = now.date().isoformat()
            return cal, cal.session_open(day), pd.Timestamp(day)

        def extend_through(_cal, last, _old, provider):
            day = str(last.date())
            sessions = [item for item in full["sessions"] if item <= day]
            return {
                **full,
                "sessions": sessions,
                "returns": {item: full["returns"][item] for item in sessions},
                "markets": {item: fit for item, fit in full["markets"].items()
                            if item <= day},
            }

        reader = FakeReader()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(online, "boundary", side_effect=session_boundary), \
                patch.object(online, "extend", side_effect=extend_through), \
                patch.object(online, "balances", return_value=({}, 100)), \
                patch.object(online, "snapshot", return_value=(100, {}, 100)), \
                patch.object(online, "plan", return_value=[{"side": "BUY"}]) as make_plan:
            first = online.execute(Path(tmp), reader, clock)
            self.assertTrue(first["decision"])
            self.assertEqual(len(first["proposals"]), 1)

            today[0] = "2019-01-04"
            recovered = online.execute(Path(tmp), reader, clock)
            self.assertFalse(recovered["decision"])
            self.assertEqual(recovered["proposals"], [])
            state_path = Path(tmp) / "live-v1.json"
            saved = online.read(state_path)["payload"]
            self.assertEqual(saved["data"]["sessions"][-2:],
                             ["2019-01-03", "2019-01-04"])
            original_state = state_path.read_bytes()

            duplicate = online.execute(Path(tmp), reader, clock)
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(duplicate["proposals"], [])
            self.assertEqual(state_path.read_bytes(), original_state)
            make_plan.assert_called_once()
