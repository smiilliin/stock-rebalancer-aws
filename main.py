"""CRRA portfolio rebalancer for the Toss Securities Open API."""

import math
import os
import uuid
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv
from simple_crra_rebalancer.crra import get_best_weights

from config import GAMMA, REBALANCE_THRESHOLD, TICKERS
from toss_client import TossClient
from weight_store import WeeklyWeightStore, current_week_key

BUY_CASH_BUFFER = 0.03


def build_target_weights(client: TossClient, week_key: str) -> dict[str, float]:
    """Estimate this week's CRRA weights from completed daily candles."""
    year, week = week_key.split("-W")
    monday = datetime.fromisocalendar(int(year), int(week), 1).date()
    cutoff = datetime.combine(monday, time.min, tzinfo=ZoneInfo("Asia/Seoul"))
    cutoff = pd.Timestamp(cutoff).tz_convert("UTC")
    closes = {symbol: client.daily_closes(symbol, count=200) for symbol in TICKERS}
    prices = pd.DataFrame(closes).sort_index().loc[lambda frame: frame.index < cutoff].dropna()
    if len(prices) < 30:
        raise RuntimeError(f"Only {len(prices)} aligned daily observations available")
    returns = prices.pct_change().dropna()
    seed = int(year) * 100 + int(week)
    weights = get_best_weights(
        returns, gamma=GAMMA, n_simulations=20000, random_seed=seed
    )
    return {symbol: float(weights[symbol]) for symbol in TICKERS}


def get_weekly_target_weights(
    client: TossClient, store: WeeklyWeightStore, week_key: str
) -> tuple[dict[str, float], bool]:
    saved = store.load()
    if saved and saved[0] == week_key:
        return saved[1], False
    weights = build_target_weights(client, week_key)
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

    prices = client.prices(TICKERS)
    buying_power = client.buying_power("USD")
    values = {
        symbol: float(by_symbol.get(symbol, {}).get("market_value", 0.0))
        for symbol in TICKERS
    }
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
        action, quantity = "HOLD", 0
        if abs(current_weight - target_weights[symbol]) >= REBALANCE_THRESHOLD:
            quantity = math.floor(abs(delta) / price)
            if quantity:
                action = "BUY" if delta > 0 else "SELL"
        plan.append(
            {
                "symbol": symbol,
                "action": action,
                "quantity": quantity,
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
    targets, updated = get_weekly_target_weights(client, WeeklyWeightStore(), week_key)
    plan, cash = make_plan(client, targets)
    print(
        f"Toss Securities | CRRA gamma={GAMMA:g} | week={week_key} "
        f"| targets={'updated' if updated else 'reused'} | buying power=${cash:,.2f}"
    )
    for row in plan:
        print(
            f"{row['symbol']:5} {row['action']:4} qty={row['quantity']:4} "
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
                row["symbol"], "SELL", row["quantity"], str(uuid.uuid4())
            ),
        )
    if sells:
        print(
            "Sell orders submitted. Refresh holdings and rerun after fills before buying."
        )
        return
    remaining_cash = cash * (1 - BUY_CASH_BUFFER)
    for row in buys:
        quantity = min(row["quantity"], math.floor(remaining_cash / row["price"]))
        if quantity <= 0:
            continue
        client.create_market_order(row["symbol"], "BUY", quantity, str(uuid.uuid4()))
        remaining_cash -= quantity * row["price"]


if __name__ == "__main__":
    main()
