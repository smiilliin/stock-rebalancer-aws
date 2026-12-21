"""CRRA portfolio rebalancer for the Toss Securities Open API."""

import math
import os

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

<<<<<<< HEAD
BUY_CASH_BUFFER = Decimal("0.01")
QUANTITY_PRECISION = Decimal("0.000001")
MONEY_PRECISION = Decimal("0.01")
=======
BUY_CASH_BUFFER = 0.03
SHARE_QUANTUM = Decimal("0.000001")
USD_QUANTUM = Decimal("0.01")
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c


# ============================================================
# Utility / Validation
# ============================================================


def D(value) -> Decimal:
    """Safely convert values to Decimal."""
    return Decimal(str(value))


def validate_target_weights(
    weights: dict[str, float],
) -> None:

    if set(weights) != set(TICKERS):
        raise RuntimeError("Target weight universe does not match TICKERS")

    for symbol, weight in weights.items():

        if not math.isfinite(weight) or weight < 0:
            raise RuntimeError(f"Invalid target weight for {symbol}: {weight}")

    total = sum(weights.values())

    if not math.isclose(
        total,
        1.0,
        rel_tol=0,
        abs_tol=1e-6,
    ):
        raise RuntimeError(f"Target weights must sum to 1.0. Got {total}")


# ============================================================
# Target Weight Estimation
# ============================================================


def build_target_weights(
    week_key: str,
) -> dict[str, float]:
    """Estimate this week's utility-mixture weights."""

    year, week = week_key.split("-W")

    monday = datetime.fromisocalendar(
        int(year),
        int(week),
        1,
    ).date()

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

    returns = pd.concat(
        return_series,
        axis=1,
    ).sort_index()

    # BOXX listing adjustment

    boxx_observed = returns["BOXX"].dropna()

    if boxx_observed.empty:
        raise RuntimeError(
            "Yahoo Finance returned no BOXX returns " "before the target week"
        )

    boxx_growth = float(np.expm1(np.log1p(boxx_observed).mean()))

    before_listing = returns.index < boxx_observed.index[0]

    returns.loc[
        before_listing,
        "BOXX",
    ] = boxx_growth

    returns = returns.dropna()

    if len(returns) < 147:
        raise RuntimeError(
            "At least 147 aligned daily returns are required. "
            f"Received {len(returns)}"
        )

    weights, selected_alpha = get_selected_mix_weights(
        returns,
        gamma=GAMMA,
        n_simulations=250,
        n_mixtures=100,
        mixture_seed=9090,
    )

    print(
        f"Selected utility mix: "
        f"CRRA={selected_alpha:.3f}, "
        f"log={1 - selected_alpha:.3f}"
    )

    result = {symbol: float(weights[symbol]) for symbol in TICKERS}

    validate_target_weights(result)

    return result


def get_weekly_target_weights(
    store: WeeklyWeightStore,
    week_key: str,
) -> tuple[dict[str, float], bool]:

    saved = store.load()

    if saved and saved[0] == week_key:

        weights = saved[1]

        validate_target_weights(weights)

        return weights, False

    weights = build_target_weights(week_key)

    store.save(
        week_key,
        weights,
    )

    return weights, True


# ============================================================
# Market Prices
# ============================================================


def get_market_prices(
    symbols: tuple[str, ...],
) -> dict[str, Decimal]:
    """Fetch latest available Yahoo one-minute prices."""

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
            raise RuntimeError(f"No recent prices for {symbol}")

        close = history["Close"]

        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]

        close = close.dropna()

        if close.empty:
            raise RuntimeError(f"No valid prices for {symbol}")

        price = D(close.iloc[-1])

        if not price.is_finite() or price <= 0:
            raise RuntimeError(f"Invalid market price for {symbol}: {price}")

        prices[symbol] = price

    return prices


# ============================================================
# Portfolio Planning
# ============================================================


def make_plan(
    client: TossClient,
    target_weights: dict[str, float],
) -> tuple[list[dict], Decimal]:

    validate_target_weights(target_weights)

    # Refuse to rebalance while previous orders are open.

    open_orders = client.open_orders()

    if open_orders:
        raise RuntimeError("Open orders exist. Resolve them before rebalancing.")

    holdings = client.holdings()

    by_symbol = {row["symbol"]: row for row in holdings}

    unknown = set(by_symbol) - set(TICKERS)

    if unknown:
        raise RuntimeError(
            "Non-portfolio holdings found: " + ", ".join(sorted(unknown))
        )

    prices = get_market_prices(TICKERS)

    buying_power = D(client.buying_power("USD"))

    if not buying_power.is_finite() or buying_power < 0:
        raise RuntimeError(f"Invalid buying power: {buying_power}")

    # Calculate current portfolio value.

    values = {}

    quantities = {}

    for symbol in TICKERS:

        quantity = D(
            by_symbol.get(
                symbol,
                {},
            ).get(
                "quantity",
                0,
            )
        )

        if not quantity.is_finite() or quantity < 0:
            raise RuntimeError(f"Invalid holding quantity for {symbol}")

        quantities[symbol] = quantity

        values[symbol] = quantity * prices[symbol]

    equity = (
        sum(
            values.values(),
            Decimal("0"),
        )
        + buying_power
    )

    if not equity.is_finite() or equity <= 0:
        raise RuntimeError(f"Invalid portfolio equity: {equity}")

    # Generate rebalance instructions.

    plan = []

    for symbol in TICKERS:

        price = prices[symbol]

        current_value = values[symbol]

        target_value = equity * D(target_weights[symbol])

        delta = target_value - current_value
<<<<<<< HEAD

        current_weight = float(current_value / equity)

        target_weight = target_weights[symbol]

        action = "HOLD"

        order_amount = Decimal("0")

        order_quantity = Decimal("0")

        weight_difference = abs(current_weight - target_weight)

        if weight_difference >= REBALANCE_THRESHOLD:

            if delta > 0:

                action = "BUY"

                order_amount = delta.quantize(
                    MONEY_PRECISION,
                    rounding=ROUND_DOWN,
                )

            elif delta < 0:

                action = "SELL"

                order_quantity = (abs(delta) / price).quantize(
                    QUANTITY_PRECISION,
                    rounding=ROUND_DOWN,
                )

                # Never sell more than currently held.

                order_quantity = min(
                    order_quantity,
                    quantities[symbol],
                )

                # Ignore negligible orders.

                if order_quantity <= 0:
                    action = "HOLD"

=======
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
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c
        plan.append(
            {
                "symbol": symbol,
                "action": action,
<<<<<<< HEAD
                "quantity": order_quantity,
=======
                "quantity": quantity,
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c
                "order_amount": order_amount,
                "price": price,
                "current_weight": current_weight,
                "target_weight": target_weight,
                "delta": delta,
            }
        )

    return plan, buying_power


# ============================================================
# Plan Display
# ============================================================


def print_plan(
    plan: list[dict],
) -> None:

    print("\n" + "=" * 85)
    print("REBALANCE PLAN")
    print("=" * 85)

    for row in plan:
<<<<<<< HEAD

        if row["action"] == "BUY":

            order_info = f"${row['order_amount']:,.2f}"

        elif row["action"] == "SELL":

            order_info = f"{row['quantity']} shares"

        else:

            order_info = "-"

        print(
            f"{row['symbol']:8} "
            f"{row['action']:5} "
            f"{order_info:18} "
            f"{row['current_weight']:7.2%} -> "
            f"{row['target_weight']:7.2%} "
=======
        order_size = (
            f"${row['order_amount']:.2f} (~{row['quantity']:.6f} shares)"
            if row["action"] == "BUY"
            else f"{row['quantity']} shares"
        )
        print(
            f"{row['symbol']:5} {row['action']:4} {order_size} "
            f"{row['current_weight']:6.2%} -> {row['target_weight']:6.2%} "
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c
            f"delta=${row['delta']:,.2f}"
        )

    print("=" * 85)


# ============================================================
# Order Execution
# ============================================================


def execute_sells(
    client: TossClient,
    plan: list[dict],
) -> bool:
    """Submit SELL orders first.

    Returns True if any SELL order was submitted.
    """

    sells = [row for row in plan if row["action"] == "SELL"]

    if not sells:
        return False

    print("\nSubmitting SELL orders...")

    for row in sells:
<<<<<<< HEAD

        quantity = row["quantity"]

        if quantity <= 0:
            continue

        result = client.sell_by_quantity(
            symbol=row["symbol"],
            quantity=quantity,
        )

        print(f"SELL submitted: {row['symbol']} " f"quantity={quantity}")

        print(result)

    return True


def execute_buys(
    client: TossClient,
    plan: list[dict],
    buying_power: Decimal,
) -> None:
    """Submit amount-based BUY orders."""

    buys = [row for row in plan if row["action"] == "BUY"]

    if not buys:
        print("No BUY orders required.")
        return

    remaining_cash = buying_power * (Decimal("1") - BUY_CASH_BUFFER)

    print(f"\nAvailable BUY budget: " f"${remaining_cash:,.2f}")

    for row in buys:

        amount = min(
            row["order_amount"],
            remaining_cash,
        )

        amount = amount.quantize(
            MONEY_PRECISION,
            rounding=ROUND_DOWN,
        )

        if amount <= 0:
            continue

        result = client.buy_by_amount(
            symbol=row["symbol"],
            amount=amount,
        )

        print(f"BUY submitted: {row['symbol']} " f"amount=${amount:,.2f}")

        print(result)

        remaining_cash -= amount

    print(f"\nRemaining estimated cash: " f"${remaining_cash:,.2f}")


# ============================================================
# Main
# ============================================================


def main() -> None:

    load_dotenv()

    dry_run = os.getenv(
        "TOSS_DRY_RUN",
        "true",
    ).lower() in {"1", "true", "yes"}

    execute = os.getenv(
        "TOSS_ENABLE_ORDERS",
        "false",
    ).lower() in {"1", "true", "yes"}

    if not dry_run and not execute:

        raise RuntimeError(
            "Orders are disabled. "
            "Set TOSS_ENABLE_ORDERS=true "
            "to enable live order submission."
        )

    if dry_run and execute:
        print("DRY RUN is enabled. " "Live orders will NOT be submitted.")

    client = TossClient()

    week_key = current_week_key()

    store = WeeklyWeightStore()

    targets, updated = get_weekly_target_weights(
        store,
        week_key,
    )

    plan, cash = make_plan(
        client,
        targets,
    )

    print(
        f"\nToss Securities | CRRA gamma={GAMMA:g} "
        f"| week={week_key} "
        f"| targets={'updated' if updated else 'reused'} "
        f"| buying power=${cash:,.2f}"
    )

    print_plan(plan)

    # Dry run protection.

    if dry_run:

        print("\nDRY RUN: No orders submitted.")

        return

    # SELL first.

    sells_submitted = execute_sells(
        client,
        plan,
    )

    if sells_submitted:

        print(
            "\nSELL orders submitted. "
            "Wait for complete execution, "
            "refresh holdings, and rerun before BUY."
        )

        return

    # BUY only when no SELL orders are required.

    execute_buys(
        client,
        plan,
        cash,
    )

    print(
        "\nRebalance execution completed. "
        "Order acceptance does not guarantee execution."
    )
=======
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
>>>>>>> bf3f67f1f89aca556a0fd83420381ba2a965b33c


if __name__ == "__main__":

    main()
