"""CRRA portfolio rebalancer for the Toss Securities Open API.

Preserves the existing weekly utility-mixture workflow while supporting:
- Decimal-based fractional-share calculations
- USD amount-based BUY orders
- fractional-quantity SELL orders
- sell-first execution
- dry-run protection
"""

import sys

# Dispatch before any dotenv, legacy configuration or broker imports.
if __name__ == "__main__" and sys.argv[1:]:
    if sys.argv[1] == "main9-live-plan":
        from main9_plan.online import cli
        raise SystemExit(cli(sys.argv[2:]))
    if sys.argv[1] == "main9-submit":
        from main9_plan.review import cli
        raise SystemExit(cli(sys.argv[2:]))
    if sys.argv[1] != "main9":
        raise SystemExit("Expected main9, main9-live-plan, main9-submit or no arguments")
    from main9_plan import cli
    raise SystemExit(cli(sys.argv[2:]))

import math
import os
from datetime import datetime
from decimal import Decimal, ROUND_DOWN

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

from utility_mix import get_m7_target_weights
from config import (
    GAMMA, REBALANCE_THRESHOLD, TARGET_ADJUSTMENT_RATE, TICKERS,
    RISK_TARGET_VOLATILITY, RISK_LOOKBACK_DAYS, RISK_HALF_LIFE_DAYS,
    RISK_MIN_HISTORY_DAYS, RISK_DEADBAND, RISK_RECOVERY_SPEED,
)
from toss_client import TossClient
from weight_store import WeeklyWeightStore, current_week_key

BUY_CASH_BUFFER = Decimal("0.01")
QUANTITY_PRECISION = Decimal("0.000001")
MONEY_PRECISION = Decimal("0.01")

# Treat numerical optimizer residue below 0.01% as a zero target.
# This prevents a nominal 0% target from leaving a few millionths of a share.
ZERO_TARGET_EPSILON = Decimal("0.0001")


# ============================================================
# Utility / Validation
# ============================================================


def D(value) -> Decimal:
    """Convert a value to Decimal without importing binary float noise."""
    return Decimal(str(value))


def validate_target_weights(weights: dict[str, float]) -> None:
    if set(weights) != set(TICKERS):
        missing = set(TICKERS) - set(weights)
        extra = set(weights) - set(TICKERS)
        raise RuntimeError(
            f"Target weight universe mismatch. Missing={missing}, extra={extra}"
        )

    for symbol, weight in weights.items():
        if not math.isfinite(float(weight)) or float(weight) < 0:
            raise RuntimeError(f"Invalid target weight for {symbol}: {weight}")

    total = sum(float(weights[symbol]) for symbol in TICKERS)
    if not math.isclose(total, 1.0, rel_tol=0, abs_tol=1e-6):
        raise RuntimeError(f"Target weights must sum to 1.0. Got {total:.12f}")


def apply_target_inertia(
    selected_weights: dict[str, float],
    current_weights: dict[str, float],
    adjustment_rate: float = TARGET_ADJUSTMENT_RATE,
) -> dict[str, float]:
    """Move a fixed fraction of current portfolio weights toward the selection."""
    validate_target_weights(selected_weights)
    if set(current_weights) != set(TICKERS):
        raise ValueError("Current weights must match the configured ticker universe")
    if not 0 < adjustment_rate <= 1:
        raise ValueError("adjustment_rate must be in (0, 1]")
    if any(not math.isfinite(float(value)) or float(value) < 0 for value in current_weights.values()):
        raise ValueError("Current weights must be finite and non-negative")
    current_total = sum(float(current_weights[symbol]) for symbol in TICKERS)
    if not math.isclose(current_total, 1.0, rel_tol=0, abs_tol=1e-6):
        raise ValueError(f"Current weights must sum to 1.0. Got {current_total:.12f}")

    weights = {
        symbol: (1 - adjustment_rate) * float(current_weights[symbol])
        + adjustment_rate * float(selected_weights[symbol])
        for symbol in TICKERS
    }
    validate_target_weights(weights)
    return weights


# ============================================================
# Target Weight Estimation
# ============================================================


def _risk_covariance(returns: pd.DataFrame) -> np.ndarray:
    sample = returns.tail(RISK_LOOKBACK_DAYS).dropna().to_numpy(dtype=float)
    if len(sample) < RISK_MIN_HISTORY_DAYS:
        raise RuntimeError(
            f"M8 risk estimation needs {RISK_MIN_HISTORY_DAYS} observations; "
            f"received {len(sample)}"
        )
    ages = np.arange(len(sample) - 1, -1, -1, dtype=float)
    probabilities = np.exp2(-ages / RISK_HALF_LIFE_DAYS)
    probabilities /= probabilities.sum()
    mean = probabilities @ sample
    centered = sample - mean
    covariance = (centered * probabilities[:, None]).T @ centered
    covariance = (covariance + covariance.T) / 2
    eigenvalues, eigenvectors = np.linalg.eigh(covariance)
    return eigenvectors @ np.diag(np.maximum(eigenvalues, 1e-12)) @ eigenvectors.T


def _m8_risk_overlay(
    base_weights: dict[str, float], returns: pd.DataFrame,
    prior_scale: float | None,
) -> tuple[dict[str, float], float, float, str]:
    """Apply Exp14 M8 risk target deadband to the M2 12% volatility cap."""
    covariance = _risk_covariance(returns)
    vector = np.array([base_weights[symbol] for symbol in TICKERS], dtype=float)
    risky = np.arange(len(TICKERS) - 1)
    cash = len(TICKERS) - 1

    def scaled(k: float) -> np.ndarray:
        result = vector.copy()
        result[risky] *= k
        result[cash] = 1.0 - result[risky].sum()
        return result

    def volatility(weights: np.ndarray) -> float:
        return float(np.sqrt(max(float(weights @ covariance @ weights), 0.0) * 252))

    before = volatility(vector)
    feasible = [k for k in np.linspace(0, 1, 2001)
                if volatility(scaled(float(k))) <= RISK_TARGET_VOLATILITY + 1e-12]
    target_scale = float(feasible[-1]) if feasible else 0.0
    previous = 1.0 if prior_scale is None else float(prior_scale)
    if target_scale < previous:
        scale, mode = target_scale, "de_risk"
    elif target_scale - previous <= RISK_DEADBAND:
        scale, mode = previous, "deadband_hold"
    else:
        scale = previous + RISK_RECOVERY_SPEED * (target_scale - previous)
        mode = "recovery_track"
    weights = scaled(scale)
    return ({symbol: float(weights[i]) for i, symbol in enumerate(TICKERS)},
            scale, before, mode)


def _load_aligned_returns(week_key: str) -> pd.DataFrame:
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

    # BOXX listing adjustment: use its observed average daily growth
    # to fill the period before its first available observation.
    if "BOXX" not in returns.columns:
        raise RuntimeError("BOXX is missing from the return matrix")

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
            "At least 147 aligned daily returns are required for the "
            "126-day history and 20-day utility blocks; received "
            f"{len(returns)}"
        )

    return returns


def build_target_weights(week_key: str) -> dict[str, float]:
    """Estimate this week's raw utility-mixture allocation."""
    returns = _load_aligned_returns(week_key)
    weights, selected_alpha = get_m7_target_weights(
        returns,
        gamma=GAMMA,
        horizon_days=20,
        n_simulations=250,
        half_life_days=126,
        max_weight=0.5,
        alpha_lookback_days=126,
        alpha_update_interval=20,
        log_cagr_retention=0.90,
        initial_alpha=0.30,
        transaction_cost_bps=10,
    )

    print(
        f"M7 rolling utility mix: CRRA={selected_alpha:.3f}, "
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

    if saved and saved[0] == week_key and store.is_current_model(week_key):
        weights = saved[1]
        validate_target_weights(weights)
        return weights, False

    weights = build_target_weights(week_key)
    # Carry the last completed M8 state into the new week's first transition.
    store.save(week_key, weights, store.load_risk_scale())
    return weights, True


# ============================================================
# Market Prices
# ============================================================


def get_market_prices(
    symbols: tuple[str, ...],
) -> dict[str, Decimal]:
    """Fetch the latest available Yahoo one-minute close for each symbol."""
    prices: dict[str, Decimal] = {}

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
            raise RuntimeError(
                f"Yahoo Finance returned no valid recent prices for {symbol}"
            )

        price = D(close.iloc[-1])
        if not price.is_finite() or price <= 0:
            raise RuntimeError(
                f"Yahoo Finance returned an invalid price for {symbol}: {price}"
            )

        prices[symbol] = price

    return prices


# ============================================================
# Portfolio Planning
# ============================================================


def make_plan(
    client: TossClient,
    target_weights: dict[str, float],
    store: WeeklyWeightStore | None = None,
    week_key: str | None = None,
) -> tuple[list[dict], Decimal]:
    validate_target_weights(target_weights)

    # Do not create another rebalance while any previous order is open.
    open_orders = client.open_orders()
    if open_orders:
        raise RuntimeError("Open orders exist. Resolve them before rebalancing.")

    holdings = client.holdings()
    by_symbol = {row["symbol"]: row for row in holdings}

    unknown = set(by_symbol) - set(TICKERS)
    if unknown:
        raise RuntimeError(
            "Non-portfolio holdings found; refusing to trade: "
            + ", ".join(sorted(unknown))
        )

    prices = {symbol: D(price) for symbol, price in get_market_prices(TICKERS).items()}
    buying_power = D(client.buying_power("USD"))

    if not buying_power.is_finite() or buying_power < 0:
        raise RuntimeError(f"Invalid buying power: {buying_power}")

    quantities: dict[str, Decimal] = {}
    values: dict[str, Decimal] = {}

    for symbol in TICKERS:
        quantity = D(by_symbol.get(symbol, {}).get("quantity", 0))

        if not quantity.is_finite() or quantity < 0:
            raise RuntimeError(f"Invalid holding quantity for {symbol}: {quantity}")

        quantities[symbol] = quantity
        values[symbol] = quantity * prices[symbol]

    equity = sum(values.values(), Decimal("0")) + buying_power
    if not equity.is_finite() or equity <= 0:
        raise RuntimeError(f"Invalid USD portfolio equity: {equity}")

    # Apply inertia to the invested ticker mix only. Cash is funding for
    # orders, not BOXX holdings; folding it into BOXX would double-count it
    # when calculating BOXX buy and sell quantities.
    invested_value = sum(values.values(), Decimal("0"))
    if invested_value > 0:
        current_weights = {
            symbol: float(values[symbol] / invested_value) for symbol in TICKERS
        }
    else:
        # Bootstrap an all-cash account directly to the selected allocation.
        current_weights = dict(target_weights)
    adjusted_weights = apply_target_inertia(target_weights, current_weights)
    print(
        f"M7 target adjustment: {TARGET_ADJUSTMENT_RATE:.0%} toward selected "
        "weights within the invested ticker mix."
    )

    if store is not None and week_key is not None:
        saved_m8_weights = store.load_m8_weights(week_key)
        if saved_m8_weights is not None:
            adjusted_weights = saved_m8_weights
            print("Reusing this week's saved M8 target weights.")
        else:
            returns = _load_aligned_returns(week_key)
            adjusted_weights, risk_scale, forecast_vol, mode = _m8_risk_overlay(
                adjusted_weights, returns, store.load_risk_scale()
            )
            store.save(week_key, target_weights, risk_scale, adjusted_weights)
            print(
                f"Exp14 M8 risk-target deadband: forecast={forecast_vol:.2%}, "
                f"risk_scale={risk_scale:.3f}, mode={mode}"
            )

    plan: list[dict] = []

    for symbol in TICKERS:
        price = prices[symbol]
        current_quantity = quantities[symbol]
        current_value = values[symbol]

        target_weight = float(adjusted_weights[symbol])
        target_weight_decimal = D(target_weight)
        target_value = equity * target_weight_decimal
        delta = target_value - current_value

        current_weight = float(current_value / equity)
        # Check the band against the final M8 target, while sizing orders from
        # the eta-blended and risk-scaled target.
        selected_weight_difference = abs(
            current_weight - float(adjusted_weights[symbol])
        )

        action = "HOLD"
        order_amount = Decimal("0")
        order_quantity = Decimal("0")
        remaining_quantity = current_quantity
        remaining_value = current_value

        if selected_weight_difference >= REBALANCE_THRESHOLD:
            if delta > 0:
                action = "BUY"
                order_amount = delta.quantize(
                    MONEY_PRECISION,
                    rounding=ROUND_DOWN,
                )

            elif delta < 0:
                action = "SELL"

                # Optimizers can return a tiny positive residue for a
                # theoretically zero allocation. Do not compare to exact 0.
                is_zero_target = target_weight_decimal <= ZERO_TARGET_EPSILON

                if is_zero_target:
                    # Liquidate the full reported holding quantity.
                    order_quantity = current_quantity
                else:
                    # Partial rebalance, rounded down to 6 decimal places.
                    order_quantity = (abs(delta) / price).quantize(
                        QUANTITY_PRECISION,
                        rounding=ROUND_DOWN,
                    )
                    order_quantity = min(
                        order_quantity,
                        current_quantity,
                    )

                remaining_quantity = current_quantity - order_quantity
                remaining_value = remaining_quantity * price

                print(
                    f"\n[SELL DIAGNOSTIC] {symbol}\n"
                    f"  Raw target weight : {target_weight:.12g}\n"
                    f"  Zero-target rule  : {is_zero_target}\n"
                    f"  Current quantity : {current_quantity}\n"
                    f"  Sell quantity    : {order_quantity}\n"
                    f"  Remaining qty    : {remaining_quantity}\n"
                    f"  Market price     : ${price}\n"
                    f"  Remaining value  : ${remaining_value:.6f}\n"
                    f"  Target weight    : {target_weight:.6%}\n"
                    f"  Current weight   : {current_weight:.6%}\n"
                )

                if order_quantity <= 0:
                    action = "HOLD"

        plan.append(
            {
                "symbol": symbol,
                "action": action,
                "quantity": order_quantity,
                "order_amount": order_amount,
                "price": price,
                "current_weight": current_weight,
                "target_weight": target_weight,
                "delta": delta,
                "remaining_quantity": remaining_quantity,
                "remaining_value": remaining_value,
            }
        )

    return plan, buying_power


# ============================================================
# Plan Display
# ============================================================


def print_plan(plan: list[dict]) -> None:
    print("\n" + "=" * 100)
    print("REBALANCE PLAN")
    print("=" * 100)

    for row in plan:
        if row["action"] == "BUY":
            order_info = f"${row['order_amount']:,.2f}"
        elif row["action"] == "SELL":
            order_info = f"{row['quantity']} shares"
        else:
            order_info = "-"

        print(
            f"{row['symbol']:8} "
            f"{row['action']:5} "
            f"{order_info:20} "
            f"{row['current_weight']:8.3%} -> "
            f"{row['target_weight']:8.3%} "
            f"delta=${row['delta']:,.2f}"
        )

    print("=" * 100)


# ============================================================
# Order Execution
# ============================================================


def execute_sells(
    client: TossClient,
    plan: list[dict],
) -> bool:
    """Submit SELL orders first; stop immediately if one fails."""
    sells = [row for row in plan if row["action"] == "SELL" and row["quantity"] > 0]

    if not sells:
        return False

    print("\nSubmitting SELL orders...")

    for row in sells:
        symbol = row["symbol"]
        quantity = row["quantity"]

        # Print before the API call so the failed symbol is unambiguous.
        print(
            f"[ORDER ATTEMPT] SELL {symbol}, "
            f"quantity={quantity}, "
            f"planned_remaining_value=${row['remaining_value']:.6f}"
        )

        try:
            result = client.sell_by_quantity(
                symbol=symbol,
                quantity=quantity,
            )
        except Exception as exc:
            print(f"[ORDER FAILED] SELL {symbol}: {exc}")
            raise

        print(f"[ORDER ACCEPTED] SELL {symbol}: {result}")

    return True


def execute_buys(
    client: TossClient,
    plan: list[dict],
    buying_power: Decimal,
) -> None:
    """Submit amount-based BUY orders using available cash only."""
    buys = [row for row in plan if row["action"] == "BUY" and row["order_amount"] > 0]

    if not buys:
        print("No BUY orders required.")
        return

    remaining_cash = buying_power * (Decimal("1") - BUY_CASH_BUFFER)

    print(f"\nAvailable BUY budget: ${remaining_cash:,.2f}")

    for row in buys:
        symbol = row["symbol"]

        amount = min(row["order_amount"], remaining_cash)
        amount = amount.quantize(
            MONEY_PRECISION,
            rounding=ROUND_DOWN,
        )

        if amount <= 0:
            print(f"[BUY SKIPPED] {symbol}: insufficient remaining cash")
            continue

        print(f"[ORDER ATTEMPT] BUY {symbol}, amount=${amount:,.2f}")

        try:
            result = client.buy_by_amount(
                symbol=symbol,
                amount=amount,
            )
        except Exception as exc:
            print(f"[ORDER FAILED] BUY {symbol}: {exc}")
            raise

        print(f"[ORDER ACCEPTED] BUY {symbol}: {result}")
        remaining_cash -= amount

    print(f"\nRemaining estimated cash: ${remaining_cash:,.2f}")


# ============================================================
# Main
# ============================================================


def main() -> None:
    load_dotenv()

    dry_run = os.getenv("TOSS_DRY_RUN", "true").lower() in {"1", "true", "yes"}
    execute = os.getenv("TOSS_ENABLE_ORDERS", "false").lower() in {"1", "true", "yes"}

    if not dry_run and not execute:
        raise RuntimeError(
            "Orders are disabled. Set TOSS_ENABLE_ORDERS=true "
            "to enable live order submission."
        )

    if dry_run:
        print("DRY RUN enabled: no live orders will be submitted.")

    client = TossClient()
    week_key = current_week_key()
    store = WeeklyWeightStore()

    targets, updated = get_weekly_target_weights(store, week_key)
    plan, cash = make_plan(client, targets, store, week_key)

    print(
        f"\nToss Securities | CRRA gamma={GAMMA:g} "
        f"| week={week_key} "
        f"| targets={'updated' if updated else 'reused'} "
        f"| buying power=${cash:,.2f}"
    )

    print_plan(plan)

    if dry_run:
        print("\nDRY RUN: No orders submitted.")
        return

    # Submit sells first. If any sell is submitted, do not buy in this run.
    sells_submitted = execute_sells(client, plan)

    if sells_submitted:
        print(
            "\nSELL orders accepted for submission. "
            "Check order status and wait for fills before rerunning. "
            "Acceptance does not guarantee execution."
        )
        return

    execute_buys(client, plan, cash)

    print(
        "\nBUY execution routine completed. "
        "Verify fills and account holdings before the next run."
    )


if __name__ == "__main__":
    main()
