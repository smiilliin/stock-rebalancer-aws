from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import yfinance as yf


_EXCHANGE_TIMEZONE = ZoneInfo("Asia/Seoul")
_SESSION_OPEN_MINUTE = 9 * 60
_SESSION_CLOSE_MINUTE = 15 * 60 + 30
_BAR_INTERVAL_MINUTES = 60
_LAST_HOURLY_BAR_START_MINUTE = _SESSION_OPEN_MINUTE + (
    (_SESSION_CLOSE_MINUTE - _SESSION_OPEN_MINUTE) // _BAR_INTERVAL_MINUTES - 1
) * _BAR_INTERVAL_MINUTES
_DAILY_CLOSE_MINUTE = 15 * 60
_INTERVAL_COUNT = 4
_MINIMUM_REALIZED_VARIANCE = 1e-12
_MAX_LOOKBACK_DAYS = 720
_MINIMUM_DAILY_RETURNS = 100


def _localize_index(index):
    if index.tz is None:
        return index.tz_localize(_EXCHANGE_TIMEZONE)
    return index.tz_convert(_EXCHANGE_TIMEZONE)


def _prepare_ticker_data(hourly_frame, daily_frame):
    if (
        hourly_frame.empty
        or daily_frame.empty
        or "Close" not in hourly_frame.columns
        or "Close" not in daily_frame.columns
    ):
        raise ValueError("Yahoo Finance returned no hourly or daily close prices.")

    bars_by_date = defaultdict(list)
    hourly_timestamps = _localize_index(hourly_frame.index)
    hourly_closes = np.asarray(hourly_frame["Close"], dtype=float)
    for timestamp, close in zip(hourly_timestamps, hourly_closes):
        if not np.isfinite(close) or close <= 0:
            continue
        minute_of_day = timestamp.hour * 60 + timestamp.minute
        if (
            _SESSION_OPEN_MINUTE <= minute_of_day < _SESSION_CLOSE_MINUTE
            and (minute_of_day - _SESSION_OPEN_MINUTE)
            % _BAR_INTERVAL_MINUTES == 0
        ):
            bars_by_date[timestamp.date()].append((minute_of_day, float(close)))

    daily_close_by_date = {}
    daily_timestamps = _localize_index(daily_frame.index)
    daily_closes = np.asarray(daily_frame["Close"], dtype=float)
    for timestamp, close in zip(daily_timestamps, daily_closes):
        if np.isfinite(close) and close > 0:
            daily_close_by_date[timestamp.date()] = float(close)

    daily_dates = sorted(daily_close_by_date)
    daily_returns = []
    interval_returns = []
    realized_variances = []
    dates = []

    for session_date in sorted(bars_by_date):
        hourly_bars = sorted(bars_by_date[session_date])
        closing_price = daily_close_by_date.get(session_date)
        daily_position = bisect_left(daily_dates, session_date)
        complete_session = (
            closing_price is not None
            and len(hourly_bars) >= 6
            and hourly_bars[0][0] == _SESSION_OPEN_MINUTE
            and hourly_bars[-1][0] == _LAST_HOURLY_BAR_START_MINUTE
            and daily_position > 0
        )

        if complete_session:
            previous_close = daily_close_by_date[daily_dates[daily_position - 1]]
            bars = hourly_bars + [(_DAILY_CLOSE_MINUTE, closing_price)]
            log_returns = np.diff(
                np.log([previous_close] + [close for _, close in bars])
            )
            interval_log_returns = np.zeros(_INTERVAL_COUNT, dtype=float)
            interval_rv = np.zeros(_INTERVAL_COUNT, dtype=float)

            for (minute, _), log_return in zip(bars, log_returns):
                interval_index = min(
                    int(
                        (minute - _SESSION_OPEN_MINUTE)
                        / (_SESSION_CLOSE_MINUTE - _SESSION_OPEN_MINUTE)
                        * _INTERVAL_COUNT
                    ),
                    _INTERVAL_COUNT - 1,
                )
                interval_log_returns[interval_index] += log_return
                interval_rv[interval_index] += log_return**2

            daily_returns.append(closing_price / previous_close - 1.0)
            interval_returns.append(np.expm1(interval_log_returns))
            realized_variances.append(
                np.maximum(interval_rv, _MINIMUM_REALIZED_VARIANCE)
            )
            dates.append(session_date.isoformat())

    return {
        "dates": dates,
        "daily_returns": np.asarray(daily_returns, dtype=float),
        "interval_returns": np.asarray(interval_returns, dtype=float),
        "intraday_realized_variances": np.asarray(realized_variances, dtype=float),
    }


def fetch_yahoo_data(tickers, lookback_days: int = 700):
    """Fetch Yahoo hourly bars for Korean listings and derive four intervals."""
    if not tickers:
        raise ValueError("Provide at least one ticker.")
    if lookback_days <= 0 or lookback_days > _MAX_LOOKBACK_DAYS:
        raise ValueError(
            f"Hourly Yahoo history must be between 1 and {_MAX_LOOKBACK_DAYS} days."
        )
    if len(set(tickers)) != len(tickers):
        raise ValueError("Ticker symbols must be unique.")
    if any(not ticker.endswith((".KS", ".KQ")) for ticker in tickers):
        raise ValueError("Use Yahoo Korean ticker suffixes .KS or .KQ.")

    end_date = datetime.now(_EXCHANGE_TIMEZONE).date()
    start_date = end_date - timedelta(days=lookback_days)
    data = {}
    for ticker in tickers:
        yahoo_ticker = yf.Ticker(ticker)
        history_options = {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
            "auto_adjust": True,
            "actions": False,
        }
        hourly_history = yahoo_ticker.history(interval="1h", **history_options)
        daily_history = yahoo_ticker.history(interval="1d", **history_options)
        if hourly_history.empty or daily_history.empty:
            raise RuntimeError(
                f"Yahoo Finance returned incomplete hourly/daily data for {ticker}; "
                "check the symbol, date range, or network connection."
            )
        data[ticker] = _prepare_ticker_data(hourly_history, daily_history)
        if len(data[ticker]["dates"]) < _MINIMUM_DAILY_RETURNS:
            raise ValueError(
                f"{ticker}: Yahoo Finance returned only "
                f"{len(data[ticker]['dates'])} complete sessions; at least "
                f"{_MINIMUM_DAILY_RETURNS} are required."
            )

    common_dates = sorted(
        set.intersection(*(set(item["dates"]) for item in data.values()))
    )
    if len(common_dates) < _MINIMUM_DAILY_RETURNS + 1:
        raise ValueError(
            "The requested tickers have fewer than "
            f"{_MINIMUM_DAILY_RETURNS + 1} complete sessions in common."
        )

    aligned = {}
    for ticker, item in data.items():
        rows = {date: index for index, date in enumerate(item["dates"])}
        indices = [rows[date] for date in common_dates]
        aligned[ticker] = {
            "dates": common_dates,
            "daily_returns": item["daily_returns"][indices],
            "interval_returns": item["interval_returns"][indices],
            "intraday_realized_variances": (
                item["intraday_realized_variances"][indices]
            ),
        }
    return aligned
