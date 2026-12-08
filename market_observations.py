import math
import logging
import time
from datetime import date, datetime, time as datetime_time, timedelta
from zoneinfo import ZoneInfo

from config import format_symbol


_LOGGER = logging.getLogger(__name__)
_KOREA_TIMEZONE = ZoneInfo("Asia/Seoul")
_SESSION_OPEN_MINUTE = 9 * 60
_SESSION_CLOSE_MINUTE = 15 * 60 + 30
_INTERVAL_COUNT = 4
_MINIMUM_REALIZED_VARIANCE = 1e-12
_DATA_DELAY_MINUTES = 2


def _interval_bucket(bar_time):
    minute = int(bar_time[:2]) * 60 + int(bar_time[2:4])
    if not _SESSION_OPEN_MINUTE <= minute < _SESSION_CLOSE_MINUTE:
        return None
    return min(
        int(
            (minute - _SESSION_OPEN_MINUTE)
            / (_SESSION_CLOSE_MINUTE - _SESSION_OPEN_MINUTE)
            * _INTERVAL_COUNT
        ),
        _INTERVAL_COUNT - 1,
    )


def _time_code(minute):
    return f"{minute // 60:02d}{minute % 60:02d}00"


def _daily_closes(client, ticker, session_date):
    start_date = (date.fromisoformat(session_date) - timedelta(days=30)).strftime(
        "%Y%m%d"
    )
    closes = client.daily_closes(
        ticker,
        start_date,
        session_date.replace("-", ""),
    )
    previous_dates = [day for day in closes if day < session_date.replace("-", "")]
    if not previous_dates:
        raise RuntimeError(f"KIS returned no previous daily close for {ticker}")
    previous_date = max(previous_dates)
    return closes, closes[previous_date]


def build_realized_observations(
    client,
    tickers,
    interval_index,
    session_date,
    *,
    now=None,
):
    if (
        isinstance(interval_index, bool)
        or not isinstance(interval_index, int)
        or interval_index not in range(_INTERVAL_COUNT)
    ):
        raise ValueError("interval_index must be an integer from 0 to 3")

    session_day = date.fromisoformat(session_date)
    now = now or datetime.now(_KOREA_TIMEZONE)
    now = now.astimezone(_KOREA_TIMEZONE)
    if now.date() != session_day:
        raise ValueError(
            "KIS intraday observations can only be fetched for today's "
            "Asia/Seoul session"
        )

    interval_length = (
        _SESSION_CLOSE_MINUTE - _SESSION_OPEN_MINUTE
    ) / _INTERVAL_COUNT
    interval_start = _SESSION_OPEN_MINUTE + interval_index * interval_length
    interval_end = _SESSION_OPEN_MINUTE + (interval_index + 1) * interval_length
    interval_end_at = datetime.combine(
        session_day,
        datetime_time.min,
        tzinfo=_KOREA_TIMEZONE,
    ) + timedelta(minutes=interval_end + _DATA_DELAY_MINUTES)
    if now < interval_end_at:
        raise RuntimeError(
            f"Interval {interval_index} is not complete or KIS data is not ready; "
            f"retry after {interval_end_at.strftime('%H:%M')} Asia/Seoul"
        )

    end_minute = math.floor(interval_end)
    start_minute = max(
        _SESSION_OPEN_MINUTE,
        math.floor(interval_start) - (1 if interval_index else 0),
    )
    observations = {
        "realized_returns": {},
        "realized_variances": {},
    }
    if interval_index == 3:
        observations["realized_daily_returns"] = {}

    for ticker in tickers:
        ticker_started_at = time.monotonic()
        _LOGGER.info(
            "market_observations status=start ticker=%s interval=%d",
            format_symbol(ticker),
            interval_index,
        )
        bars = client.intraday_bars(
            ticker,
            _time_code(start_minute),
            _time_code(end_minute),
        )
        previous_close = None
        if interval_index == 0:
            _, previous_close = _daily_closes(client, ticker, session_date)
        else:
            previous_bars = []
            for bar in bars:
                bucket = _interval_bucket(bar["time"])
                if bucket is not None and bucket < interval_index:
                    previous_bars.append(bar)
            if not previous_bars:
                raise RuntimeError(
                    f"KIS returned no prior interval close for {ticker} "
                    f"before interval {interval_index}"
                )
            previous_close = previous_bars[-1]["close"]

        log_return_sum = 0.0
        realized_variance = 0.0
        included_bars = 0
        for bar in bars:
            if _interval_bucket(bar["time"]) != interval_index:
                continue
            close = bar["close"]
            log_return = math.log(close / previous_close)
            log_return_sum += log_return
            realized_variance += log_return**2
            previous_close = close
            included_bars += 1

        if included_bars == 0:
            raise RuntimeError(
                f"KIS returned no completed bars for {ticker} interval "
                f"{interval_index}"
            )
        observations["realized_returns"][ticker] = math.expm1(log_return_sum)
        observations["realized_variances"][ticker] = max(
            realized_variance,
            _MINIMUM_REALIZED_VARIANCE,
        )

        if interval_index == 3:
            closes, previous_daily_close = _daily_closes(
                client,
                ticker,
                session_date,
            )
            today_close = closes.get(session_date.replace("-", ""))
            if today_close is None:
                raise RuntimeError(
                    f"KIS has not published the closing price for {ticker} "
                    f"on {session_date}"
                )
            observations["realized_daily_returns"][ticker] = (
                today_close / previous_daily_close - 1.0
            )
        _LOGGER.info(
            "market_observations status=done ticker=%s interval=%d "
            "duration_ms=%.0f",
            format_symbol(ticker),
            interval_index,
            (time.monotonic() - ticker_started_at) * 1000,
        )

    return observations
