"""Offline only. No broker interface."""
import argparse
from decimal import Decimal as D, ROUND_DOWN, DecimalException
import json
import os
from pathlib import Path
import sys
import tempfile
from .model import ALL, check, digest, load_model, replay

BAND = D(".0025")
MINIMUM = D("1")
FEE = D(".001")
RESERVE = D(".01")


def unique(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result, f"duplicate {key}")
        result[key] = value
    return result


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def amount(x):
    n = D(str(x))
    check(n.is_finite() and 0 <= n < D("1e15"), "invalid amount")
    return n


def validate(s, day):
    positions = s["holdings"]
    check(isinstance(positions, dict), "holdings must map symbols to positions")
    unknown = sorted(set(positions)-set(ALL))
    check(not unknown, "Disallowed holdings / 허용 외 보유 종목: " + ", ".join(unknown))
    check(set(s)=={"date","usd","holdings","quotes","open_orders","settled"}, "unknown snapshot fields")
    check(s["open_orders"] == [] and s["settled"] is True, "pending order or unsettled fills")
    check(s["date"] == day, "stale snapshot")
    return value_account(s,day)


def value_account(s,day):
    positions = s["holdings"]
    cash = amount(s["usd"])
    assets = {}
    for symbol in ALL:
        quote = s["quotes"][symbol]
        price = amount(quote["price"])
        check(quote["date"] == day and price>0, "stale/invalid quote "+symbol)
        pos = positions.get(symbol, dict(quantity=0,sellable=0))
        qty, free = amount(pos["quantity"]), amount(pos["sellable"])
        check(free <= qty, "invalid sellable "+symbol)
        assets[symbol] = price, qty, free
    nav = cash + sum(p*q for p,q,_ in assets.values())
    check(nav>0, "empty account")
    return cash, assets, nav


def plan(account, target):
    cash, assets, nav = account
    sells, buys = [], {}
    for symbol, weight in zip(ALL, target, strict=True):
        price, qty, free = assets[symbol]
        gap = nav*D(str(weight))-qty*price
        if abs(gap)<=nav*BAND:
            continue
        if gap<0:
            size = min(free,-gap/price).quantize(D(".000001"), rounding=ROUND_DOWN)
            if size*price >= MINIMUM:
                sells.append(dict(symbol=symbol, side="SELL", quantity=str(size),
                                  estimated_net=str(size*price*(1-FEE))))
        elif gap>=MINIMUM:
            buys[symbol] = gap
    if not buys:
        return sells
    # Plan both sides together, like the offline self-financing tracking ledger.
    # Estimated proceeds size the proposal only; submission waits for actual cash.
    projected_cash = cash + sum((D(order["estimated_net"]) for order in sells), D(0))
    factor = min(D(1), max(D(0),projected_cash-RESERVE)/((1+FEE)*sum(buys.values())))
    result = list(sells)
    for symbol, gap in buys.items():
        usd = (gap*factor).quantize(D(".01"), rounding=ROUND_DOWN)
        if usd>=MINIMUM:
            result.append(dict(symbol=symbol, side="BUY", usd=str(usd), fee=str(usd*FEE)))
    return result


def run(snapshot, market, state_dir, start, day):
    s = read(snapshot)
    account = validate(s,day)
    data = read(market)
    check(data["sessions"][0]==start, "incorrect start")
    rows = {r["date"]:r for r in replay(data,day,load_model())}
    current = rows[day]
    fingerprint = digest(s)
    # Serialize writers. A stale lock requires manual inspection after a crash.
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir/"writer.lock"
    path = state_dir/"shadow.json"
    with lock.open("x") as f:
        f.write(str(os.getpid()))
    try:
        if path.exists():
            saved = read(path)
            old = saved["shadow"]
            check(saved["version"]==1 and saved["start"]==start and
                  rows.get(old["date"])==old, "rollback, changed history or state")
            if old["date"]==day:
                check(saved["snapshot"]==fingerprint, "changed snapshot on completed day")
                return saved
        orders = plan(account,current["target"]) if current["decision"] else []
        out = dict(version=1, dry_run=True, start=start, symbols=ALL, shadow=current,
                   snapshot=fingerprint, proposals=orders, usd=str(account[0]),nav=str(account[2]))
        with tempfile.NamedTemporaryFile(mode="w",dir=state_dir,delete=False) as tmp:
            json.dump(out,tmp,allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name,path)
        return out
    finally:
        lock.unlink()


def cli(argv):
    p = argparse.ArgumentParser(prog="main.py main9",allow_abbrev=False)
    for name in ("snapshot","market","state-dir"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--start",required=True)
    p.add_argument("--as-of",required=True)
    args = p.parse_args(argv)
    try:
        print(json.dumps(run(args.snapshot,args.market,args.state_dir,args.start,args.as_of)))
        return 0
    except (OSError, KeyError, ValueError, TypeError, IndexError, DecimalException, ArithmeticError) as exc:
        print("Main9 dry-run stopped:",str(exc).encode(sys.stderr.encoding or "utf8", "backslashreplace").decode(sys.stderr.encoding or "utf8"),file=sys.stderr)
        return 2
