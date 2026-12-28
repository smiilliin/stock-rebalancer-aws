"""Only the explicit main9-live-plan subcommand invokes these reads."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

from . import ALL, BAND, plan, read
from .broker import Reader, balances, snapshot
from .market import boundary, extend, download
from .model import PlanError, check, digest, load_model, replay


@contextmanager
def exclusive(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "live.lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # OS releases lock on close or process exit


def save(path, record):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as tmp:
        json.dump(dict(payload=record, checksum=digest(record)), tmp, allow_nan=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def weight_report(account, target):
    cash, assets, nav = account
    rows = []
    for symbol, weight in zip(ALL, target, strict=True):
        price, quantity, _ = assets.get(symbol, (0, 0, 0))
        current = float(price * quantity / nav) * 100
        desired = float(weight) * 100
        rows.append(dict(symbol=symbol, current_pct=round(current, 4),
                         target_pct=round(desired, 4), gap_pp=round(desired-current, 4)))
    current = float(cash / nav) * 100
    rows.append(dict(symbol="USD", current_pct=round(current, 4), target_pct=0.0,
                     gap_pp=round(-current, 4)))
    return rows


def next_policy_session(calendar, day, count):
    previous = day
    for _ in range(5):
        day = str(calendar.next_session(day).date())
        count = 0 if day[:7] != previous[:7] else count + 1
        if count % 5 == 0:
            return day
        previous = day
    raise PlanError("cannot identify next policy session")


def format_weights(weights):
    rows = [f"{'Symbol':<8}{'Current %':>12}{'Target %':>12}{'Gap pp':>12}",
            "-" * 44]
    for row in weights:
        rows.append(f"{row['symbol']:<8}{row['current_pct']:>12.2f}{row['target_pct']:>12.2f}{row['gap_pp']:>+12.2f}")
    rows.append("-" * 44)
    current = sum(row["current_pct"] for row in weights)
    target = sum(row["target_pct"] for row in weights)
    rows.append(f"{'Total':<8}{current:>12.2f}{target:>12.2f}{target-current:>+12.2f}")
    return "\n".join(rows)


def format_orders(proposals):
    if not proposals:
        return "No orders."
    from decimal import Decimal as D
    rows = [f"{'Side':<6}{'Symbol':<9}{'Shares':>12}{'Buy USD':>12}{'Est sell USD':>15}",
            "-"*54]
    total_buy = D(0)
    total_sell = D(0)
    for p in proposals:
        if p["side"] == "SELL":
            net = D(str(p["estimated_net"]))
            total_sell += net
            rows.append(f"{'SELL':<6}{p['symbol']:<9}{p['quantity']:>12}{'-':>12}{net:>15.2f}")
        else:
            usd = D(str(p["usd"]))
            total_buy += usd
            rows.append(f"{'BUY':<6}{p['symbol']:<9}{'-':>12}{usd:>12.2f}{'-':>15}")
    rows.append("-"*54)
    rows.append(f"{'Total':<27}{total_buy:>12.2f}{total_sell:>15.2f}")
    return "\n".join(rows)


def format_report(result):
    if "weights" not in result:
        return json.dumps(result)
    lines = [
        f"Main9 | completed session {result['completed']}",
        f"Policy update: {'YES' if result['policy_updated'] else 'NO'} | next policy session: {result['next_policy_session']}",
        format_weights(result["weights"]),
    ]
    lines.append(f"Order band: {result['order_band_pp']} pp | Proposals: {len(result['proposals'])}")
    lines.append("Reason: " + result["reason"])
    lines.append("")
    lines.append(format_orders(result["proposals"]))
    return "\n".join(lines)


def execute(folder, reader, clock, provider=download):
    initial = balances(reader)  # before any state access
    cal, opening, last = boundary(clock())
    day = str(last.date())
    account_key = digest(["main9", reader.account])
    with exclusive(folder):
        path = folder / "live-v1.json"
        model = load_model()
        data = None
        duplicate = False

        if path.exists():
            obj = read(path)
            old = obj["payload"]
            check(
                digest(old) == obj["checksum"]
                and old["version"] == 1
                and old["account"] == account_key,
                "wrong account or corrupt state",
            )
            data = old["data"]
            prev = data["sessions"][-1]
            check(
                cal.sessions_in_range(data["sessions"][0], prev)
                .strftime("%Y-%m-%d")
                .tolist()
                == data["sessions"],
                "revised session calendar",
            )
            check(
                list(replay(data, prev, model))[-1] == old["shadow"],
                "changed model/history",
            )
            duplicate = prev == day
        data = extend(cal, last, data, provider)
        shadow = list(replay(data, day, model))[-1]
        acct = snapshot(reader, clock, day, opening, initial)
        _, opened, completed = boundary(clock())
        check(
            opened == opening and completed == last, "session changed during processing"
        )
        # The shadow policy changes on its research schedule; the live account
        # tracks the latest shadow weights whenever the planner is run.
        proposals = plan(acct, shadow["target"])
        result = dict(
            dry_run=True,
            completed=day,
            policy_updated=shadow["decision"],
            duplicate=duplicate,
            proposals=proposals,
            weights=weight_report(acct, shadow["target"]),
            order_band_pp=float(BAND)*100,
            next_policy_session=next_policy_session(cal, day, shadow["session"]),
            reason=("sell_and_buy" if {p["side"] for p in proposals} == {"SELL", "BUY"} else
                    "sell_only" if proposals and proposals[0]["side"]=="SELL" else
                    "buy_from_usd" if proposals else "no_orders_meet_band_or_minimum"),
        )
        record = dict(version=1, account=account_key, data=data, shadow=shadow)
        if not duplicate:
            save(path, record)
        else:
            # Preserve the exact stored model record on repeated execution.
            record = old
        from .review import make_review, holding_snapshot, REVIEW_NAME
        review = make_review(record, proposals, clock(), holding_snapshot(acct))
        save(folder / REVIEW_NAME, review)
        result["plan_saved"] = True
        return result


def cli(argv):
    p = argparse.ArgumentParser(prog="main.py main9-live-plan", allow_abbrev=False)
    p.add_argument("--state-dir", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        result = execute(args.state_dir, Reader(), lambda: datetime.now(timezone.utc))
        print(format_report(result))
        return 0
    except Exception as exc:
        # Never echo a provider response, token, account number or URL.
        message = str(exc) if isinstance(exc, PlanError) else type(exc).__name__
        print("Main9 plan stopped:", message, file=sys.stderr)
        return 2
