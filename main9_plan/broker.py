"""Closed list of authenticated reads. Only OAuth can use POST."""
import json
import os
import time
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

from . import ALL, amount, unique, value_account
from .model import check, PlanError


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
            endpoint = path.split("?",1)[0]
            if endpoint.startswith("/api/v1/orders/"):
                endpoint = "/api/v1/orders/{id}"
            raise PlanError(f"Toss HTTP {exc.code} ({endpoint})") from None
        except (URLError, TimeoutError):
            endpoint = path.split("?",1)[0]
            if endpoint.startswith("/api/v1/orders/"):
                endpoint = "/api/v1/orders/{id}"
            raise PlanError(f"Toss connection failed ({endpoint})") from None
        except json.JSONDecodeError:
            endpoint = path.split("?",1)[0]
            if endpoint.startswith("/api/v1/orders/"):
                endpoint = "/api/v1/orders/{id}"
            raise PlanError(f"Toss invalid JSON ({endpoint})") from None

    def get(self, route, **params):
        check(route in self.routes, "unsupported read")
        headers = {"Authorization":"Bearer "+self.token, "Accept":"application/json"}
        if route != "prices":
            headers["X-Tossinvest-Account"] = self.account
        time.sleep(.25)
        path = "/api/v1/"+route+("?" + urlencode(params) if params else "")
        data = self.fetch(path, headers)
        check(isinstance(data,dict) and "error" not in data and data.get("result") is not None, "missing "+route)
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


OPEN_ORDER_FIELDS = (("orders", "orders"), ("conditional-orders", "conditionalOrders"))
_ORDER_STATES = frozenset(("PENDING", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE",
                           "WATCHING", "PAUSED", "ORDERING", "ORDERED", "COMPLETED",
                           "EXPIRED", "FILLED", "CANCELED", "REJECTED", "REPLACED",
                           "CANCEL_REJECTED", "REPLACE_REJECTED", "OPEN"))

def summarize_open_orders(result, field):
    """Return only non-identifying diagnostics; never echo provider records."""
    if not isinstance(result, dict):
        return dict(list_type=type(result).__name__, count=None, has_next="invalid",
                    cursor_present=None, states={})
    rows = result.get(field)
    more = result.get("hasNext")
    states = {}
    if isinstance(rows, list):
        for row in rows:
            status = row.get("status") if isinstance(row, dict) else None
            status = status if isinstance(status, str) and status in _ORDER_STATES else "OTHER"
            states[status] = states.get(status, 0) + 1
    return dict(list_type=type(rows).__name__, count=len(rows) if isinstance(rows, list) else None,
                has_next=more if type(more) is bool else "missing" if "hasNext" not in result else type(more).__name__,
                cursor_present=bool(result.get("nextCursor")), states=states)

def check_open_orders(result, route, field):
    diag = summarize_open_orders(result, field)
    detail = json.dumps(diag, separators=(",", ":"))
    check(isinstance(result, dict) and isinstance(result.get(field), list),
          "invalid order response "+route+": "+detail)
    check(result.get("hasNext") is False and not result.get("nextCursor"),
          "incomplete "+route+": "+detail)
    # Inactive domestic conditional orders outside the US portfolio are not
    # competing orders. Continue to reject active, malformed or incomplete lists.
    rows = result[field]
    if route == "conditional-orders" and rows and all(
        isinstance(row, dict) and row.get("status") == "PAUSED"
        and row.get("market") == "KR" and row.get("symbol") not in ALL
        and isinstance(row.get("symbol"), str) and row["symbol"]
        for row in rows
    ):
        return
    check(not rows, "pending "+route+": "+detail)

def balances(reader):
    qty = positions(reader)
    for route,field in OPEN_ORDER_FIELDS:
        result = reader.get(route,status="OPEN")
        check_open_orders(result, route, field)
    bp = reader.get("buying-power",currency="USD")
    check(bp["currency"]=="USD","wrong cash currency")
    return qty,amount(bp["cashBuyingPower"])


def fresh_quotes(reader, clock, session, opening):
    # Compare exchange timestamps to the local clock, with a small allowance
    # for server clock skew / whole-second rounding and one transient retry.
    for attempt in range(2):
        rows = reader.get("prices",symbols=",".join(ALL))
        check(isinstance(rows,list) and len(rows)==len(ALL), "incomplete prices")
        quotes = {}
        now = clock()
        stale = []
        for r in rows:
            s = r["symbol"]
            check(s in ALL and s not in quotes and r["currency"]=="USD", "invalid price row")
            check(isinstance(r.get("timestamp"),str), "missing timestamp "+s)
            try:
                stamp = datetime.fromisoformat(r["timestamp"])
            except ValueError:
                raise PlanError("invalid timestamp "+s) from None
            check(stamp.tzinfo is not None, "timestamp missing timezone "+s)
            age = (now-stamp).total_seconds()
            if stamp < opening or not -5 <= age <= 900:
                stale.append(f"{s} (age={age:.1f}s)")
            quotes[s] = dict(date=session,price=r["lastPrice"])
        if not stale:
            return quotes
        if attempt == 0:
            time.sleep(.5)
    raise PlanError("stale price "+", ".join(stale))


def snapshot(reader, clock, session, opening, initial):
    qty,cash = initial
    held = {}
    for s,q in qty.items():
        free = amount(reader.get("sellable-quantity",symbol=s)["sellableQuantity"]) if q else q
        held[s] = dict(quantity=q,sellable=free)
    check(balances(reader)==initial, "account changed during read")
    quotes = fresh_quotes(reader, clock, session, opening)
    # Use the offline validator for numeric/budget invariants. OPEN checks above
    # cannot certify settlement. Only cashBuyingPower enters the proxy NAV.
    return value_account(dict(usd=cash,holdings=held,quotes=quotes),session)
