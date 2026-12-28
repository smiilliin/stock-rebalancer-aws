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
from main9_plan.broker import Reader, balances, positions, snapshot, check_open_orders, summarize_open_orders, fresh_quotes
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

    def test_empty_conditional_orders_and_missing_optional_cursor_pass(self):
        check_open_orders({"conditionalOrders": [], "hasNext": False}, "conditional-orders", "conditionalOrders")

    def test_conditional_order_diagnostics_distinguish_pending_and_incomplete(self):
        with self.assertRaisesRegex(ValueError, 'pending conditional-orders.*WATCHING'):
            check_open_orders({"conditionalOrders": [{"status": "WATCHING", "private_id": "never-log"}], "hasNext": False},
                              "conditional-orders", "conditionalOrders")
        for value in (True, None, "false"):
            with self.assertRaisesRegex(ValueError, "incomplete conditional-orders"):
                check_open_orders({"conditionalOrders": [], "hasNext": value}, "conditional-orders", "conditionalOrders")
        with self.assertRaisesRegex(ValueError, "incomplete conditional-orders") as exc:
            check_open_orders({"conditionalOrders": [], "hasNext": False, "nextCursor": "private-cursor"},
                              "conditional-orders", "conditionalOrders")
        self.assertNotIn("private-cursor", str(exc.exception))
        with self.assertRaisesRegex(ValueError, "invalid order response"):
            check_open_orders({"conditionalOrders": None, "hasNext": False}, "conditional-orders", "conditionalOrders")
        self.assertEqual(summarize_open_orders({"conditionalOrders":[{"status":"private-string"}],"hasNext":False},
                                               "conditionalOrders")["states"], {"OTHER": 1})

    def test_ignores_only_complete_inactive_domestic_conditional_orders(self):
        paused = {"symbol": "0023A0", "market": "KR", "status": "PAUSED"}
        valid = {"conditionalOrders": [paused], "hasNext": False}
        check_open_orders(valid, "conditional-orders", "conditionalOrders")
        for row in ({**paused, "status": "WATCHING"}, {**paused, "market": "US", "symbol": "KO"}, {"status":"PAUSED"}):
            with self.assertRaisesRegex(ValueError, "pending"):
                check_open_orders({"conditionalOrders":[row], "hasNext":False},
                                  "conditional-orders","conditionalOrders")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            check_open_orders({**valid, "hasNext":True}, "conditional-orders","conditionalOrders")
        with self.assertRaisesRegex(ValueError, "pending"):
            check_open_orders({"orders":[paused], "hasNext":False}, "orders","orders")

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

    def test_quote_clock_skew_and_transient_retry(self):
        now = lambda: datetime(2026,12,24,20,0,tzinfo=timezone.utc)
        opening = datetime(2026,12,24,14,30,tzinfo=timezone.utc)
        fields=FakeReader().quotes
        slightly_future=[{**r,"timestamp":"2026-12-24T20:00:01+00:00"} for r in fields]
        self.assertEqual(len(fresh_quotes(FakeReader(quotes=slightly_future),now,"2026-12-24",opening)),6)
        from unittest.mock import Mock
        reader=Mock()
        reader.get.side_effect=[[{**r,"timestamp":"2026-12-24T19:00:00+00:00"} for r in fields],fields]
        self.assertEqual(len(fresh_quotes(reader,now,"2026-12-24",opening)),6)
        self.assertEqual(reader.get.call_count,2)

    def test_http_error_reports_endpoint_without_private_request(self):
        from urllib.error import HTTPError
        from unittest.mock import Mock
        reader=Reader.__new__(Reader)
        reader.http=Mock()
        reader.http.open.side_effect=HTTPError("https://example.invalid",429,"private error",{},None)
        with self.assertRaisesRegex(ValueError,r"Toss HTTP 429 .*orders/"):
            reader.fetch("/api/v1/orders/private-id",{})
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
    def test_plan_order_table(self):
        table=online.format_orders([{"symbol":"KO","side":"SELL","quantity":"0.491638","estimated_net":"46.71"},
                                    {"symbol":"V","side":"BUY","usd":"121.45","fee":"0.12145"}])
        self.assertIn("Shares",table)
        self.assertIn("KO",table)
        self.assertIn("121.45",table)
        self.assertIn("46.71",table)
        self.assertNotIn("{",table)

    def test_weight_report_cash_separate_from_boxx(self):
        from decimal import Decimal as D
        rows = online.weight_report((D("25"), {"KO": (D("50"), D("1"), D("1")),
                                              "BOXX": (D("25"), D("1"), D("1"))}, D("100")),
                                    [.16,.16,.16,.16,.16,.20])
        report = {r["symbol"]:r for r in rows}
        self.assertEqual(report["KO"]["current_pct"],50)
        self.assertEqual(report["BOXX"]["current_pct"],25)
        self.assertEqual(report["USD"]["current_pct"],25)
        self.assertEqual(report["KO"]["gap_pp"],-34)
        self.assertEqual(sum(r["current_pct"] for r in rows),100)
        table = online.format_weights(rows)
        self.assertIn("Current %", table)
        self.assertIn("Target %", table)
        self.assertIn("Gap pp", table)
        self.assertIn("-34.00", table)
        self.assertIn("USD", table)
        self.assertIn("Total", table)
        self.assertEqual(table.splitlines()[-1].split()[1:3], ["100.00", "100.00"])

    def test_next_decision_accounts_for_month_boundary(self):
        cal = xc.get_calendar("XNYS", start="2026-12-01", end="2027-01-31")
        self.assertEqual(online.next_policy_session(cal,"2026-12-24",17),"2026-12-30")
        self.assertEqual(online.next_policy_session(cal,"2026-12-31",21),"2027-01-04")

    def test_plan_cli_does_not_require_read_only_flag(self):
        with patch.object(online, "Reader") as reader, patch.object(online, "execute", return_value={"dry_run": True}) as execute:
            self.assertEqual(online.cli(["--state-dir", "fixture"]), 0)
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(execute.call_count, 1)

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
            self.assertTrue(first["policy_updated"])
            self.assertEqual(len(first["proposals"]), 1)

            today[0] = "2019-01-04"
            recovered = online.execute(Path(tmp), reader, clock)
            self.assertFalse(recovered["policy_updated"])
            self.assertEqual(recovered["proposals"], [{"side":"BUY"}])
            state_path = Path(tmp) / "live-v1.json"
            saved = online.read(state_path)["payload"]
            self.assertEqual(saved["data"]["sessions"][-2:],
                             ["2019-01-03", "2019-01-04"])
            original_state = state_path.read_bytes()

            duplicate = online.execute(Path(tmp), reader, clock)
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(duplicate["proposals"], [{"side":"BUY"}])
            self.assertEqual(state_path.read_bytes(), original_state)
            self.assertEqual(make_plan.call_count, 3)
