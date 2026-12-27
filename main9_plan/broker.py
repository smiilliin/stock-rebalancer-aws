"""Closed list of authenticated reads. Only OAuth can use POST."""
import json
import os
import time
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

from . import ALL, amount, unique, value_account
from .model import check


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Reader:
    routes = frozenset(("holdings", "orders", "conditional-orders", "buying-power",
                        "sellable-quantity", "prices"))

    def __init__(self, environ=None, opener=None):
        env = os.environ if environ is None else environ
        self.account = env["TOSS_ACCOUNT_SEQ"]
        check(self.account.isascii() and self.account.isdigit(), "account configuration")
        self.http = opener or build_opener(NoRedirect())
        body = urlencode(dict(grant_type="client_credentials",client_id=env["TOSS_CLIENT_ID"],
                              client_secret=env["TOSS_CLIENT_SECRET"])).encode()
        self.token = self.fetch("/oauth2/token", {}, body)["access_token"]
        check(isinstance(self.token,str) and self.token, "OAuth failed")

    def fetch(self, path, headers, body=None):
        req = Request("https://openapi.tossinvest.com"+path, data=body,
                      headers=headers, method="POST" if body else "GET")
        try:
            with self.http.open(req, timeout=12) as resp:
                return json.load(resp, parse_float=Decimal, object_pairs_hook=unique)
        except HTTPError as exc:
            raise ValueError(f"Toss HTTP {exc.code}") from None

    def get(self, route, **params):
        check(route in self.routes, "unsupported read")
        headers = {"Authorization":"Bearer "+self.token, "Accept":"application/json"}
        if route != "prices":
            headers["X-Tossinvest-Account"] = self.account
        time.sleep(.25)
        path = "/api/v1/"+route+("?" + urlencode(params) if params else "")
        data = self.fetch(path, headers)
        check("error" not in data and data.get("result") is not None, "missing "+route)
        return data["result"]


def positions(reader):
    result = reader.get("holdings")
    rows = result["items"]
    check(isinstance(rows,list), "holdings missing")
    symbols = [r["symbol"] for r in rows]
    bad = [str(s) for s in symbols if s not in ALL]
    check(not bad, "Disallowed holdings: "+", ".join(bad))
    check(not result.get("hasNext") and not result.get("nextCursor") and
          len(set(symbols))==len(rows), "incomplete/duplicate holdings")
    check(all(r["currency"]=="USD" and r["marketCountry"]=="US" for r in rows),
          "non-US or non-USD holding")
    return {r["symbol"]:amount(r["quantity"]) for r in rows}


def balances(reader):
    qty = positions(reader)
    for route,field in (("orders","orders"),("conditional-orders","conditionalOrders")):
        result = reader.get(route,status="OPEN")
        check(result[field]==[] and result["hasNext"] is False and not result.get("nextCursor"),
              "pending or incomplete "+route)
    bp = reader.get("buying-power",currency="USD")
    check(bp["currency"]=="USD","wrong cash currency")
    return qty,amount(bp["cashBuyingPower"])


def snapshot(reader, clock, session, opening, initial):
    qty,cash = initial
    held = {}
    for s,q in qty.items():
        free = amount(reader.get("sellable-quantity",symbol=s)["sellableQuantity"]) if q else q
        held[s] = dict(quantity=q,sellable=free)
    check(balances(reader)==initial, "account changed during read")
    rows = reader.get("prices",symbols=",".join(ALL))
    check(isinstance(rows,list) and len(rows)==6, "incomplete prices")
    quotes = {}
    now = clock()
    for r in rows:
        s = r["symbol"]
        check(s in ALL and s not in quotes and r["currency"]=="USD", "invalid price row")
        check(isinstance(r.get("timestamp"),str), "missing timestamp "+s)
        stamp = datetime.fromisoformat(r["timestamp"])
        check(stamp.tzinfo and stamp>=opening and 0 <= (now-stamp).total_seconds() <= 900,
              "stale price "+s)
        quotes[s] = dict(date=session,price=r["lastPrice"])
    # Use the offline validator for numeric/budget invariants. OPEN checks above
    # cannot certify settlement. Only cashBuyingPower enters the proxy NAV.
    return value_account(dict(usd=cash,holdings=held,quotes=quotes),session)
