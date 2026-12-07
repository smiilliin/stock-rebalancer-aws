import math
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from market_observations import build_realized_observations


_KOREA_TIMEZONE = ZoneInfo("Asia/Seoul")


class FakeMarketDataClient:
    def __init__(self, bars, closes=None):
        self.bars = bars
        self.closes = closes or {}
        self.intraday_calls = []
        self.daily_calls = []

    def intraday_bars(self, ticker, start_time, end_time):
        self.intraday_calls.append((ticker, start_time, end_time))
        return self.bars[ticker]

    def daily_closes(self, ticker, start_date, end_date):
        self.daily_calls.append((ticker, start_date, end_date))
        return self.closes[ticker]


class TestMarketObservations(unittest.TestCase):
    def test_calculates_first_interval_return_and_variance_from_previous_close(self):
        client = FakeMarketDataClient(
            {"AAA": [
                {"time": "090000", "close": 100.0},
                {"time": "090100", "close": 101.0},
                {"time": "103700", "close": 102.0},
            ]},
            {"AAA": {"20261204": 99.0}},
        )

        observations = build_realized_observations(
            client,
            ["AAA"],
            0,
            "2026-12-07",
            now=datetime(2026, 12, 7, 10, 43, tzinfo=_KOREA_TIMEZONE),
        )

        expected_variance = sum(
            math.log(current / previous) ** 2
            for previous, current in ((99.0, 100.0), (100.0, 101.0), (101.0, 102.0))
        )
        self.assertAlmostEqual(
            observations["realized_returns"]["AAA"],
            102 / 99 - 1,
        )
        self.assertAlmostEqual(
            observations["realized_variances"]["AAA"],
            expected_variance,
        )
        self.assertEqual(client.intraday_calls, [("AAA", "090000", "103700")])

    def test_excludes_previous_and_next_interval_bars(self):
        client = FakeMarketDataClient(
            {
                "AAA": [
                    {"time": "103600", "close": 100.0},
                    {"time": "103700", "close": 101.0},
                    {"time": "103800", "close": 102.0},
                    {"time": "121400", "close": 103.0},
                    {"time": "121500", "close": 104.0},
                ]
            }
        )

        observations = build_realized_observations(
            client,
            ["AAA"],
            1,
            "2026-12-07",
            now=datetime(2026, 12, 7, 12, 20, tzinfo=_KOREA_TIMEZONE),
        )

        self.assertAlmostEqual(
            observations["realized_returns"]["AAA"],
            103 / 101 - 1,
        )
        self.assertAlmostEqual(
            observations["realized_variances"]["AAA"],
            math.log(102 / 101) ** 2 + math.log(103 / 102) ** 2,
        )
        self.assertEqual(client.intraday_calls, [("AAA", "103600", "121500")])
        self.assertEqual(client.daily_calls, [])

    def test_last_interval_requires_today_close_and_adds_daily_return(self):
        client = FakeMarketDataClient(
            {
                "AAA": [
                    {"time": "135100", "close": 100.0},
                    {"time": "135300", "close": 101.0},
                    {"time": "152900", "close": 102.0},
                ]
            },
            {"AAA": {"20261204": 99.0, "20261207": 102.0}},
        )

        observations = build_realized_observations(
            client,
            ["AAA"],
            3,
            "2026-12-07",
            now=datetime(2026, 12, 7, 15, 35, tzinfo=_KOREA_TIMEZONE),
        )

        self.assertEqual(
            observations["realized_daily_returns"],
            {"AAA": 102 / 99 - 1},
        )
        self.assertEqual(client.intraday_calls, [("AAA", "135100", "153000")])

    def test_refuses_to_process_interval_before_its_data_window_completes(self):
        client = FakeMarketDataClient({"AAA": []})

        with self.assertRaisesRegex(RuntimeError, "not complete"):
            build_realized_observations(
                client,
                ["AAA"],
                0,
                "2026-12-07",
                now=datetime(2026, 12, 7, 10, 38, tzinfo=_KOREA_TIMEZONE),
            )

        self.assertEqual(client.intraday_calls, [])


if __name__ == "__main__":
    unittest.main()
