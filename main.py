"""CRRA portfolio rebalancer for the Toss Securities Open API."""

import math
import os
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_DOWN

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from utility_mix import get_selected_mix_weights

from config import GAMMA, REBALANCE_THRESHOLD, TICKERS
from toss_client import TossClient
from weight_store import WeeklyWeightStore, current_week_key

BUY_CASH_BUFFER = 0.03
SHARE_QUANTUM = Decimal("0.000001")
USD_QUANTUM = Decimal("0.01")


def build_target_weights(week_key: str) -> dict[str, float]:
    """Estimate this week's utility-mixture weights from Yahoo daily history."""
    year, week = week_key.split("-W")
    monday = datetime.fromisocalendar(int(year), int(week), 1).date()
    return_series = []
    for symbol in TICKERS:
        prices = yf.download(
            symbol,
            period="10y",
            interval="1d",
            auto_adjust=True,
            progress=False,
        )
        if prices.empty or "Close" not in prices:
            raise RuntimeError(f"Yahoo Finance returned no daily prices for {symbol}")
        close = prices["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
        if close.index.tz is not None:
            close.index = close.index.tz_localize(None)
        returns = close.pct_change().rename(symbol)
        returns = returns.loc[returns.index.date < monday]
        return_series.append(returns)

    returns = pd.concat(return_series, axis=1).sort_index()
    boxx_observed = returns["BOXX"].dropna()
    if boxx_observed.empty:
        raise RuntimeError(
            "Yahoo Finance returned no BOXX returns before the target week"
        )
    boxx_growth = float(np.expm1(np.log1p(boxx_observed).mean()))
    before_listing = returns.index < boxx_observed.index[0]
    returns.loc[before_listing, "BOXX"] = boxx_growth
    returns = returns.dropna()
    if len(returns) < 147:
        raise RuntimeError(
            "At least 147 aligned daily returns are required for the 126-day "
            "history and 20-day utility blocks; received "
            f"{len(returns)}"
        )
    weights, selected_alpha = get_selected_mix_weights(
        returns,
        gamma=GAMMA,
        n_simulations=250,
        n_mixtures=100,
        mixture_seed=9090,
    )
    print(
        f"Selected utility mix: CRRA={selected_alpha:.3f}, "
        f"log={1 - selected_alpha:.3f}"
    )
    return {symbol: float(weights[symbol]) for symbol in TICKERS}


def get_market_prices(symbols: tuple[str, ...]) -> dict[str, float]:
    """Fetch the latest available Yahoo one-minute close for each symbol."""
    prices = {}
    for symbol in symbols:
        history = yf.download(
            symbol,
            period="1d",
            interval="1m",
            auto_adjust=True,
            progress=False,
        )
        if history.empty or "Close" not in history:
            raise RuntimeError(f"Yahoo Finance returned no recent prices for {symbol}")
        close = history["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
        close = close.dropna()
        if close.empty:
            raise RuntimeError(f"Yahoo Finance returned no recent prices for {symbol}")
        price = float(close.iloc[-1])
        if not math.isfinite(price) or price <= 0:
            raise RuntimeError(f"Yahoo Finance returned an invalid price for {symbol}")
        prices[symbol] = price
    return prices


def get_weekly_target_weights(
    store: WeeklyWeightStore, week_key: str
) -> tuple[dict[str, float], bool]:
    saved = store.load()
    if saved and saved[0] == week_key:
        return saved[1], False
    weights = build_target_weights(week_key)
    store.save(week_key, weights)
    return weights, True


def make_plan(
    client: TossClient, target_weights: dict[str, float]
) -> tuple[list[dict], float]:
    open_orders = client.open_orders()
    if open_orders:
        raise RuntimeError(
            "Open orders exist; refusing a second rebalance until they are resolved"
        )
    holdings = client.holdings()
    by_symbol = {row["symbol"]: row for row in holdings}
    unknown = set(by_symbol) - set(TICKERS)
    if unknown:
        raise RuntimeError(
            "Non-portfolio holdings found; refusing to trade: "
            + ", ".join(sorted(unknown))
        )

    prices = get_market_prices(TICKERS)
    buying_power = client.buying_power("USD")
    values = {}
    for symbol in TICKERS:
        quantity = float(by_symbol.get(symbol, {}).get("quantity", 0.0))
        if not math.isfinite(quantity) or quantity < 0:
            raise RuntimeError(f"Invalid holding quantity for {symbol}: {quantity}")
        values[symbol] = quantity * prices[symbol]
    equity = sum(values.values()) + buying_power
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError(f"Invalid USD portfolio equity: {equity}")

    plan = []
    for symbol in TICKERS:
        price = prices[symbol]
        current_value = values[symbol]
        target_value = equity * target_weights[symbol]
        delta = target_value - current_value
        current_weight = current_value / equity
        action, quantity, order_amount = "HOLD", Decimal("0"), None
        if abs(current_weight - target_weights[symbol]) >= REBALANCE_THRESHOLD:
            quantity = Decimal(str(abs(delta) / price)).quantize(
                SHARE_QUANTUM, rounding=ROUND_DOWN
            )
            if delta > 0:
                order_amount = Decimal(str(delta)).quantize(
                    USD_QUANTUM, rounding=ROUND_DOWN
                )
                if order_amount > 0:
                    action = "BUY"
            elif quantity > 0:
                action = "SELL"
        plan.append(
            {
                "symbol": symbol,
                "action": action,
                "quantity": quantity,
                "order_amount": order_amount,
                "price": price,
                "current_weight": current_weight,
                "target_weight": target_weights[symbol],
                "delta": delta,
            }
        )
    return plan, buying_power


def main() -> None:
    load_dotenv()
    dry_run = os.getenv("TOSS_DRY_RUN", "true").lower() in {"1", "true", "yes"}
    execute = os.getenv("TOSS_ENABLE_ORDERS", "false").lower() in {"1", "true", "yes"}
    if not dry_run and not execute:
        raise RuntimeError(
            "Orders are disabled. Set TOSS_ENABLE_ORDERS=true to enable live order submission."
        )

    client = TossClient()
    week_key = current_week_key()
    targets, updated = get_weekly_target_weights(WeeklyWeightStore(), week_key)
    plan, cash = make_plan(client, targets)
    print(
        f"Toss Securities | CRRA gamma={GAMMA:g} | week={week_key} "
        f"| targets={'updated' if updated else 'reused'} | buying power=${cash:,.2f}"
    )
    for row in plan:
        order_size = (
            f"${row['order_amount']:.2f} (~{row['quantity']:.6f} shares)"
            if row["action"] == "BUY"
            else f"{row['quantity']} shares"
        )
        print(
            f"{row['symbol']:5} {row['action']:4} {order_size} "
            f"{row['current_weight']:6.2%} -> {row['target_weight']:6.2%} "
            f"delta=${row['delta']:,.2f}"
        )
    if dry_run:
        print("DRY RUN: no orders submitted.")
        return

    # Sell first and stop on the first error. Re-run after fills before buying.
    sells = [row for row in plan if row["action"] == "SELL"]
    buys = [row for row in plan if row["action"] == "BUY"]
    for row in sells:
        print(
            "SELL submitted:",
            client.create_market_order(
                row["symbol"],
                "SELL",
                str(uuid.uuid4()),
                quantity=row["quantity"],
            ),
        )
    if sells:
        print(
            "Sell orders submitted. Refresh holdings and rerun after fills before buying."
        )
        return
    remaining_cash = Decimal(str(cash * (1 - BUY_CASH_BUFFER))).quantize(
        USD_QUANTUM, rounding=ROUND_DOWN
    )
    for row in buys:
        order_amount = min(row["order_amount"], remaining_cash).quantize(
            USD_QUANTUM, rounding=ROUND_DOWN
        )
        if order_amount <= 0:
            continue
        client.create_market_order(
            row["symbol"],
            "BUY",
            str(uuid.uuid4()),
            order_amount=order_amount,
        )
        remaining_cash -= order_amount


if __name__ == "__main__":
    main()
