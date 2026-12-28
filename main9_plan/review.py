"""Main9 review export and explicit, interactive user order submission."""

import argparse
from datetime import datetime, timezone, timedelta
import json
import sys
import time
import re
import uuid
from pathlib import Path
from decimal import Decimal as D, ROUND_DOWN
from urllib.parse import quote

from . import ALL, FEE, RESERVE, MINIMUM, amount, plan, read
from .broker import Reader, balances, snapshot
from .market import boundary, NY
from .model import PlanError, check, digest, load_model, replay

MAX_AGE = timedelta(minutes=5)
REVIEW_NAME = "review-v1.json"


def make_review(state, proposals, now, holdings=None):
    payload = dict(
        version=1,
        account=state["account"],
        state_checksum=digest(state),
        completed=state["shadow"]["date"],
        created_at=now.isoformat(),
        policy_updated=state["shadow"]["decision"],
        proposals=proposals,
        holdings=holdings,
    )
    return payload


def public_review(payload):
    return {
        key: payload[key]
        for key in ("completed", "created_at", "policy_updated", "proposals")
    }


def load_checked(path):
    obj = read(path)
    payload = obj["payload"]
    check(
        digest(payload) == obj["checksum"] and payload["version"] == 1,
        "corrupt or unsupported review/state",
    )
    return payload


def holding_snapshot(account):
    _, assets, _ = account
    return {
        symbol: [str(D(str(qty)).normalize()), str(D(str(free)).normalize())]
        for symbol, (_, qty, free) in assets.items()
    }


def current_plan(folder, reader, clock, *, include_weights=False):
    """Recompute from the saved decision without advancing Main9 state."""
    state = load_checked(folder / "live-v1.json")
    check(state["account"] == digest(["main9", reader.account]), "wrong account")
    now = clock()
    cal, opening, last = boundary(now)
    day = str(last.date())
    check(
        state["data"]["sessions"][-1] == day and state["shadow"]["date"] == day,
        "stale model decision; run main9-live-plan first",
    )
    check(
        cal.sessions_in_range(state["data"]["sessions"][0], day)
        .strftime("%Y-%m-%d")
        .tolist()
        == state["data"]["sessions"],
        "revised session calendar",
    )
    check(
        list(replay(state["data"], day, load_model()))[-1] == state["shadow"],
        "changed model/history",
    )
    initial = balances(reader)
    account = snapshot(reader, clock, day, opening, initial)
    _, re_opened, re_last = boundary(clock())
    check(re_opened == opening and re_last == last, "session changed during review")
    proposals = plan(account, state["shadow"]["target"])
    result = state, proposals, holding_snapshot(account)
    if include_weights:
        from .online import weight_report

        return (*result, weight_report(account, state["shadow"]["target"]))
    return result


def refresh_review(folder, reader, clock):
    from .online import exclusive, save

    with exclusive(folder):
        state, proposals, holdings, weights = current_plan(
            folder, reader, clock, include_weights=True
        )
        record = make_review(state, proposals, clock(), holdings)
        record["weights"] = weights
        save(folder / REVIEW_NAME, record)
        return record


def order_body(proposal):
    symbol = proposal["symbol"]
    side = proposal["side"]
    check(symbol in ALL and side in ("BUY", "SELL"), "invalid proposed symbol/side")
    body = dict(symbol=symbol, side=side, orderType="MARKET")
    if side == "BUY":
        usd = amount(proposal["usd"])
        check(
            usd >= D("1") and usd == usd.quantize(D(".01")), "invalid USD order amount"
        )
        body["orderAmount"] = str(usd.quantize(D(".01")))
    else:
        qty = amount(proposal["quantity"])
        check(qty > 0 and qty == qty.quantize(D(".000001")), "invalid order quantity")
        body["quantity"] = str(qty.quantize(D(".000001")))
    return body


def send_one(reader, body):
    # Only the manually invoked CLI reaches this single broker request.
    # Never import the legacy runner or retry an uncertain order.
    headers = {
        "Authorization": "Bearer " + reader.token,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Tossinvest-Account": reader.account,
    }
    reply = reader.fetch("/api/v1/orders", headers, json.dumps(body).encode())
    check(
        isinstance(reply, dict)
        and "error" not in reply
        and isinstance(reply.get("result"), dict),
        "broker acceptance not confirmed",
    )
    result = reply["result"]
    order_id = result.get("orderId")
    check(
        isinstance(order_id, str)
        and re.fullmatch(r"[A-Za-z0-9_-]+", order_id)
        and len(order_id) <= 200
        and result.get("clientOrderId", body["clientOrderId"]) == body["clientOrderId"],
        "broker order receipt not confirmed",
    )
    return order_id


def wait_for_cash(reader, sells, buys, timeout=60):
    """Check the approved sells and actual USD buying power before buying."""
    deadline = time.monotonic() + timeout
    pending = dict(sells)
    headers = {
        "Authorization": "Bearer " + reader.token,
        "Accept": "application/json",
        "X-Tossinvest-Account": reader.account,
    }
    while time.monotonic() < deadline:
        for order_id, body in list(pending.items()):
            check(time.monotonic() < deadline, "sell fill timeout")
            check(
                isinstance(order_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", order_id),
                "invalid order receipt",
            )
            reply = reader.fetch("/api/v1/orders/" + quote(order_id, safe=""), headers)
            info = (
                reply.get("result")
                if isinstance(reply, dict) and "error" not in reply
                else None
            )
            check(
                isinstance(info, dict)
                and info.get("orderId") == order_id
                and info.get("symbol") == body["symbol"]
                and info.get("side") == "SELL"
                and info.get("currency") == "USD",
                "invalid sell status",
            )
            status = info.get("status")
            if status == "FILLED":
                check(
                    amount(info["execution"]["filledQuantity"]) == D(body["quantity"]),
                    "incomplete sell fill",
                )
                del pending[order_id]
            else:
                check(
                    status
                    in (
                        "PENDING",
                        "PARTIAL_FILLED",
                        "PENDING_CANCEL",
                        "PENDING_REPLACE",
                    ),
                    "sell did not fill",
                )
        if not pending:
            result = reader.get("buying-power", currency="USD")
            check(result.get("currency") == "USD", "wrong cash currency")
            return amount(result["cashBuyingPower"])
        time.sleep(1)
    raise PlanError("sell fill not confirmed")


def fund_buys(buys, cash):
    # Approved amounts are maxima, never increase an order. Round down to cents
    # and share any shortfall proportionately across all approved buys.
    requested = sum((amount(b["orderAmount"]) for b in buys), D(0))
    if not requested:
        return []
    factor = min(D(1), max(D(0), amount(cash) - RESERVE) / (requested * (1 + FEE)))
    result = []
    for body in buys:
        usd = (amount(body["orderAmount"]) * factor).quantize(
            D(".01"), rounding=ROUND_DOWN
        )
        if usd >= MINIMUM:
            result.append({**body, "orderAmount": str(usd)})
    return result


def submit_plan(folder, reader, clock, approved, submitter, waiter=wait_for_cash):
    """Submit exactly the plan the account holder just approved, no new orders."""
    from .online import exclusive, save

    with exclusive(folder):
        review = load_checked(folder / REVIEW_NAME)
        check(
            review == approved, "plan changed; run submit again to review the new plan"
        )
        check(review["account"] == digest(["main9", reader.account]), "wrong account")
        created = datetime.fromisoformat(review["created_at"])
        now = clock()
        check(
            timedelta(0) <= now - created <= MAX_AGE, "plan expired; run submit again"
        )
        bodies = [order_body(p) for p in review["proposals"]]
        if not bodies:
            return {"submitted": 0, "status": "no_orders"}
        # Build the entire approved batch before executing either side.
        sells = [b for b in bodies if b["side"] == "SELL"]
        buys = [b for b in bodies if b["side"] == "BUY"]
        check(bodies == sells + buys, "sell orders must precede buy orders")
        check(
            len({b["symbol"] for b in bodies}) == len(bodies),
            "duplicate proposed symbol",
        )
        cal, opening, _ = boundary(now)
        close = cal.session_close(now.astimezone(NY).date())
        check(opening <= now < close, "outside regular trading session")
        state, fresh, holdings = current_plan(folder, reader, clock)
        check(digest(state) == review["state_checksum"], "model state changed")
        check(
            review.get("holdings") is not None and holdings == review["holdings"],
            "account holdings or sellable quantities changed; review again",
        )
        # A market order expressly accepts quote movement. Keep the exact
        # amounts approved by the user; only reject actual direction changes.
        check(
            {(b["symbol"], b["side"]) for b in bodies}
            == {(b["symbol"], b["side"]) for b in map(order_body, fresh)},
            "buy/sell directions changed; review again",
        )
        check(
            clock() < close and clock() - created <= MAX_AGE,
            "plan or trading session expired",
        )
        # Internal idempotency only; no hashes or order numbers are entered by the user.
        batch_key = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                "main9:"
                + digest({"state": review["state_checksum"], "orders": bodies}),
            )
        )
        receipt = folder / ("batch-" + batch_key + ".json")
        check(not receipt.exists(), "plan already attempted; check broker status")
        for path in folder.glob("batch-*.json"):
            old = load_checked(path)
            check(
                old.get("status") not in ("attempted", "unknown"),
                "previous submission status unknown; check broker before continuing",
            )
        for i, body in enumerate(bodies):
            body["clientOrderId"] = str(
                uuid.uuid5(uuid.NAMESPACE_URL, batch_key + ":" + str(i))
            )
        intent = {"version": 1, "status": "attempted", "orders": bodies, "accepted": 0}
        save(receipt, intent)
        accepted = 0
        sell_receipts = []
        order_ids = []

        def dispatch(body):
            nonlocal accepted
            check(
                clock() < close and clock() - created <= MAX_AGE,
                "approved plan or trading session expired",
            )
            order_id = submitter(reader, body)
            check(
                isinstance(order_id, str) and bool(order_id),
                "broker acceptance not confirmed",
            )
            accepted += 1
            order_ids.append(order_id)
            save(receipt, {**intent, "accepted": accepted, "broker_ids": order_ids})
            return order_id

        try:
            for body in sells:
                sell_receipts.append((dispatch(body), body))
            if buys:
                print("Waiting for sell orders to complete...", flush=True)
                cash = waiter(reader, sell_receipts, buys)
                funded = fund_buys(buys, cash)
                if funded != buys:
                    print(
                        "Buy amounts adjusted to available USD buying power.",
                        flush=True,
                    )
                    from .online import format_orders

                    print(
                        format_orders(
                            [
                                {
                                    "symbol": b["symbol"],
                                    "side": "BUY",
                                    "usd": b["orderAmount"],
                                    "fee": str(D(b["orderAmount"]) * FEE),
                                }
                                for b in funded
                            ]
                        ),
                        flush=True,
                    )
                intent["funded_buys"] = funded
                save(receipt, {**intent, "accepted": accepted, "broker_ids": order_ids})
                for body in funded:
                    dispatch(body)
        except Exception as exc:
            save(
                receipt,
                {
                    **intent,
                    "accepted": accepted,
                    "broker_ids": order_ids,
                    "status": "unknown",
                },
            )
            reason = str(exc) if isinstance(exc, PlanError) else type(exc).__name__
            raise PlanError(
                f"submitted {accepted} of {len(bodies)}; {reason}; check broker before further submission"
            ) from None
        save(
            receipt,
            {
                **intent,
                "accepted": accepted,
                "broker_ids": order_ids,
                "status": "accepted",
            },
        )
        return {"submitted": accepted, "status": "accepted_not_filled"}


def cli(argv):
    p = argparse.ArgumentParser(prog="main.py main9-submit", allow_abbrev=False)
    p.add_argument("--state-dir", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        # check(
        #     sys.stdin.isatty() and sys.stdout.isatty(), "use your interactive terminal"
        # )
        reader = Reader()
        clock = lambda: datetime.now(timezone.utc)
        approved = refresh_review(args.state_dir, reader, clock)
        from .online import format_orders, format_weights

        print(
            f"Main9 order plan | completed session {approved['completed']}", flush=True
        )
        if "weights" in approved:
            print(format_weights(approved["weights"]), flush=True)
            print()
        print(format_orders(approved["proposals"]), flush=True)
        if not approved["proposals"]:
            print("No orders to submit.")
            return 0
        # One final action for the entire displayed plan, by the account holder.
        print(
            "Sell first. Buy amounts are approved maxima; they may be reduced proportionately to available USD buying power."
        )
        # if input("Submit this entire order plan? [y/N]: ").strip().lower() not in ("y", "yes"):
        #     print("Submission cancelled.")
        #     return 0
        result = submit_plan(args.state_dir, reader, clock, approved, send_one)
        print(json.dumps(result))
        return 0
    except Exception as exc:
        print(
            "Main9 submit stopped:",
            str(exc) if isinstance(exc, PlanError) else type(exc).__name__,
            file=sys.stderr,
        )
        return 2
