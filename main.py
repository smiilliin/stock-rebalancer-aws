import math
import os
import time
import json
from urllib.request import Request, urlopen

from config import (
    LEVERAGE_URL,
    PORTFOLIOS,
    REBALANCE_THRESHOLD,
    format_symbol,
)
from kis_client import KISClient

POLL_INTERVAL = 3
SELL_CONFIRM_TIMEOUT = 90
BUY_CASH_BUFFER = 0.03


def fetch_leverage(url=LEVERAGE_URL):
    request = Request(url, headers={"User-Agent": "stock-rebalancer/1.0"})

    try:
        with urlopen(request, timeout=10) as response:
            payload = json.load(response)
    except Exception as exc:
        raise RuntimeError(f"Failed to fetch leverage data from {url}") from exc

    leverage = payload.get("leverage") if isinstance(payload, dict) else None
    if isinstance(leverage, bool) or not isinstance(leverage, (int, float)):
        raise RuntimeError("Leverage data has no valid numeric 'leverage' value")
    if not math.isfinite(leverage) or not 0.0 <= leverage <= 1.0:
        raise RuntimeError(f"Leverage must be between 0 and 1, received {leverage}")

    return float(leverage)


def build_target_weights():
    if set(PORTFOLIOS) != {"QSXI-ISA"}:
        raise ValueError("This runner is restricted to QSXI-ISA")

    base_weights = PORTFOLIOS["QSXI-ISA"]["weights"]

    if abs(sum(base_weights.values()) - 1.0) > 1e-6:
        raise ValueError("QSXI-ISA stock weights must sum to 100%")

    if any(weight < 0 for weight in base_weights.values()):
        raise ValueError("Stock weights cannot be negative")

    leverage = fetch_leverage()
    weights = {symbol: weight * leverage for symbol, weight in base_weights.items()}
    return weights


def normalize_open_orders(rows):
    if isinstance(rows, dict):
        rows = [rows]

    return {
        row.get("pdno") or row.get("ovrs_pdno")
        for row in rows
        if row.get("pdno") or row.get("ovrs_pdno")
    }


def build_unexpected_sell_orders(positions, target_weights, open_orders):
    open_symbols = normalize_open_orders(open_orders)
    unexpected = set(positions) - set(target_weights)
    orders = []

    for symbol in sorted(unexpected):
        position = positions[symbol]
        qty = position.get("qty", 0)
        if qty <= 0 or int(qty) != qty:
            raise RuntimeError(
                f"Invalid unexpected holding quantity for {symbol}: {qty}"
            )
        if symbol in open_symbols:
            raise RuntimeError(
                f"Unexpected holding has an open order; refusing to duplicate: {symbol}"
            )
        orders.append(
            {
                "symbol": symbol,
                "qty": int(qty),
                "market_value": position.get("market_value", 0.0),
            }
        )

    return orders


def calculate_orders(
    positions,
    target_weights,
    prices,
    open_orders,
    *,
    portfolio_equity=None,
):
    unexpected = set(positions) - set(target_weights)
    if unexpected:
        raise RuntimeError(
            "Unexpected holdings; refusing to rebalance: "
            + ", ".join(sorted(unexpected))
        )

    invested_equity = sum(p.get("market_value", 0.0) for p in positions.values())

    portfolio_equity = (
        invested_equity if portfolio_equity is None else portfolio_equity
    )

    if portfolio_equity <= 0:
        raise RuntimeError("No invested assets to allocate")

    open_symbols = normalize_open_orders(open_orders)
    orders = []

    for symbol, target_weight in target_weights.items():
        price = prices[symbol]
        if price <= 0:
            raise RuntimeError(f"Invalid price for {symbol}")

        current_value = positions.get(symbol, {}).get("market_value", 0.0)
        current_weight = current_value / portfolio_equity
        target_value = portfolio_equity * target_weight
        difference = target_value - current_value

        row = {
            "symbol": symbol,
            "current_value": current_value,
            "current_weight": current_weight,
            "target_value": target_value,
            "target_weight": target_weight,
            "difference": difference,
            "price": price,
            "qty": 0,
        }

        if symbol in open_symbols:
            row["action"] = "SKIP (open order)"
        elif abs(current_weight - target_weight) < REBALANCE_THRESHOLD:
            row["action"] = "HOLD (within band)"
        else:
            qty = math.floor(abs(difference) / price)
            row["qty"] = qty

            if qty == 0:
                row["action"] = "HOLD (less than 1 share)"
            else:
                row["action"] = "BUY" if difference > 0 else "SELL"

        orders.append(row)

    return orders


def print_plan(title, orders):
    print(f"\n--- {title} ---")

    for order in orders:
        print(
            f"{format_symbol(order['symbol']):32} "
            f"{order['action']:24} "
            f"{order['current_weight']:6.2%} -> "
            f"{order['target_weight']:6.2%} | "
            f"diff ₩{order['difference']:,.0f} | "
            f"qty={order['qty']}"
        )


def wait_for_full_sells(client, sell_orders, original_positions):
    """Proceed only when each submitted sell is reflected in holdings."""

    if not sell_orders:
        return True

    deadline = time.monotonic() + SELL_CONFIRM_TIMEOUT

    while time.monotonic() < deadline:
        positions = client.account_snapshot()
        open_symbols = normalize_open_orders(client.open_orders())

        all_filled = True

        for order in sell_orders:
            symbol = order["symbol"]
            before_qty = original_positions.get(symbol, {}).get("qty", 0)

            now_qty = positions.get(symbol, {}).get("qty", 0)

            sold_qty = before_qty - now_qty

            if sold_qty < order["qty"] or symbol in open_symbols:
                all_filled = False
                break

        if all_filled:
            print("Sell quantity changes confirmed.")
            return True

        time.sleep(POLL_INTERVAL)

    print(
        "WARNING: sell fills were not fully confirmed within "
        f"{SELL_CONFIRM_TIMEOUT}s. No buy orders will be submitted."
    )
    return False


def main():
    from dotenv import load_dotenv

    load_dotenv()

    dry_run = os.getenv("KIS_DRY_RUN", "true").lower() in {"1", "true", "yes"}

    enable_orders = os.getenv("KIS_ENABLE_ORDERS", "false").lower() in {
        "1",
        "true",
        "yes",
    }

    if not dry_run and not enable_orders:
        raise RuntimeError(
            "Live orders disabled. Explicitly set " "KIS_ENABLE_ORDERS=true to enable."
        )

    client = KISClient()
    weights = build_target_weights()

    positions = client.account_snapshot()

    open_orders = client.open_orders()
    unexpected_sells = build_unexpected_sell_orders(positions, weights, open_orders)
    if unexpected_sells:
        print("\n--- NON-TARGET HOLDINGS ---")
        for order in unexpected_sells:
            print(
                f"{format_symbol(order['symbol'])} SELL {order['qty']} shares "
                f"(value ₩{order['market_value']:,.0f})"
            )

        if dry_run:
            print("DRY RUN: non-target holdings would be sold; no orders submitted.")
            return

        for order in unexpected_sells:
            result = client.submit_market_order(order["symbol"], "SELL", order["qty"])
            print(
                f"NON-TARGET SELL submitted: {format_symbol(order['symbol'])} "
                f"qty={order['qty']} response={result.get('output')}"
            )

        if not wait_for_full_sells(client, unexpected_sells, positions):
            return

        positions = client.account_snapshot()
        open_orders = client.open_orders()

    prices = {symbol: client.latest_price(symbol) for symbol in weights}
    reference_symbol = next(iter(weights))
    cash = client.orderable_cash(reference_symbol, prices[reference_symbol])
    equity = sum(p["market_value"] for p in positions.values())
    if equity <= 0:
        raise RuntimeError("Invalid account equity")

    orders = calculate_orders(
        positions,
        weights,
        prices,
        open_orders,
    )

    print(
        f"KIS {client.env.upper()} | QSXI-ISA | "
        f"equity ₩{equity:,.0f} | cash ₩{cash:,.0f}"
    )
    print_plan("INITIAL PLAN", orders)

    sells = [o for o in orders if o["action"] == "SELL"]
    buys = [o for o in orders if o["action"] == "BUY"]

    if dry_run:
        print("\nDRY RUN: no orders submitted.")
        print("Buy quantities will be recalculated after sell fills.")
        return

    if not enable_orders:
        raise RuntimeError("Order submission is disabled")

    # Submit sells first.
    for order in sells:
        result = client.submit_market_order(order["symbol"], "SELL", order["qty"])
        print(
            f"SELL submitted: {format_symbol(order['symbol'])} "
            f"qty={order['qty']} response={result.get('output')}"
        )

    # Never treat an unfilled sell as available buying power.
    if sells and not wait_for_full_sells(client, sells, positions):
        return

    # Refresh all account information after the sell phase.
    positions = client.account_snapshot()

    open_orders = client.open_orders()
    prices = {symbol: client.latest_price(symbol) for symbol in weights}
    reference_symbol = next(iter(weights))
    cash = client.orderable_cash(reference_symbol, prices[reference_symbol])

    # Recalculate using refreshed holdings and prices.
    refreshed_orders = calculate_orders(
        positions,
        weights,
        prices,
        open_orders,
    )
    print_plan("REFRESHED PLAN", refreshed_orders)

    buys = [o for o in refreshed_orders if o["action"] == "BUY"]

    # Conservative budget: leave a buffer for fees and price movement.
    available_budget = cash * (1 - BUY_CASH_BUFFER)

    for order in buys:
        symbol = order["symbol"]
        price = prices[symbol]

        # Recompute from the refreshed target difference.
        qty_by_target = math.floor(max(order["difference"], 0) / price)
        qty_by_cash = math.floor(available_budget / price)
        qty = min(qty_by_target, qty_by_cash)

        if qty <= 0:
            print(
                f"BUY skipped: {format_symbol(symbol)}; insufficient budget "
                f"(available budget ₩{available_budget:,.0f})"
            )
            continue

        estimated_cost = qty * price

        result = client.submit_market_order(symbol, "BUY", qty)

        available_budget -= estimated_cost

        print(
            f"BUY submitted: {format_symbol(symbol)} qty={qty} "
            f"estimated cost ₩{estimated_cost:,.0f} "
            f"response={result.get('output')}"
        )

    print(
        "\nOrder submission phase complete. "
        "Check KIS order status and account balances for final fills."
    )


if __name__ == "__main__":
    main()
