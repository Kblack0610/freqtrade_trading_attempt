#!/usr/bin/env python3
"""Broker accounts over their official API: paper accounts, and read-only reads of real ones (docs/platforms.md).

  python -m lab.money.broker read    # one broker_balances row per account, for every source whose keys are set
  python -m lab.money.broker drill   # Alpaca paper: rest one share far below the market, read it back, cancel it, read it back
  python -m lab.money.broker drill tastytrade_sandbox   # the same drill on the Tastytrade cert sandbox

Sources, each with its own env:
- Alpaca paper (ALPACA_PAPER_KEY_ID, ALPACA_PAPER_SECRET_KEY). AlpacaPaper refuses any base URL whose host is not the
  paper API's, so no config or env can point it at real money. It and TastytradeSandbox are the only clients here that can place an order.
- Robinhood Crypto (ROBINHOOD_API_KEY, ROBINHOOD_PRIVATE_KEY: the base64 Ed25519 seed). A real account, read only.
- SnapTrade (SNAPTRADE_CLIENT_ID, SNAPTRADE_CONSUMER_KEY: a Personal API key). Reads the accounts the person
  connected with a read connection, Fidelity first. A real account, read only.
- Alpaca market data on the same paper key (AlpacaData): daily closes for lab/inputs/calls.py, GET only, data host only.
- Kraken (KRAKEN_API_KEY, KRAKEN_API_SECRET: the person's full-permission key, deployed via home-config #937 (ask aPbc4G)). A real account, read only.
- Polymarket US (POLYMARKET_US_KEY_ID, POLYMARKET_US_SECRET_KEY: the base64 Ed25519 key from polymarket.us/developer).
  A real account, read only.
- Tastytrade (TASTYTRADE_CLIENT_ID, TASTYTRADE_CLIENT_SECRET, TASTYTRADE_REFRESH_TOKEN: a personal OAuth app and its
  grant). Real accounts, read only.
- Tastytrade cert sandbox (TASTYTRADE_SANDBOX_CLIENT_ID, TASTYTRADE_SANDBOX_CLIENT_SECRET,
  TASTYTRADE_SANDBOX_REFRESH_TOKEN: a sandbox OAuth app and its grant). TastytradeSandbox refuses any host but
  api.cert.tastyworks.com; it places orders, for the drill only.

The real-account clients have no order method. Robinhood, SnapTrade and Polymarket US send only GET. Tastytrade
sends GET, plus the one POST that trades its refresh token for an access token, scoped `read` so it cannot trade. Kraken's
private API takes POST for every call, reads included, so KrakenRead sends POST to its READS paths only (Balance, TradeBalance) and refuses
any other path before a request leaves; a key that could trade still cannot from here. A live order would go through lab/stages/live.py's door (docs/live.md), never by widening these. A source with no
keys is skipped; with none set, `read` prints that and exits 0, as lab/money/wallet.py does with no accounts, so its job can
exist before the keys do.

Every request goes through the one paced client, lab/core/api.py Api, with each platform's pace, retries and
shared budget in lab/money/broker.toml beside its published limit; a signed request is re-signed on every retry. Errors
carry the HTTP status and the broker's message, never a key. `read` stores a failed source as an error row and still
exits 0: a dead key or a provider outage is one account's or source's fault, alerted by name after three failed reads
on trader_broker_failed_reads (home-config TraderBrokerReadFailing), so the job fails only when the reader itself does
(a crash, the database, the deadline). `drill` exits 1 unless the order was seen resting and then canceled (lab/stages/drill.py, writing to
demo_orders).
"""

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from lab.core.db import connect
from lab.market import Fill, Position
from lab.core.api import Api, https_host, num, when
from lab.stages.drill import await_terminal, rest_and_cancel
from lab.events.polymarket import PolymarketUSRead

CONFIG = Path(os.environ.get("BROKER_CONFIG", Path(__file__).resolve().parent / "broker.toml"))
PAPER_HOST = "paper-api.alpaca.markets"
DATA_HOST = "data.alpaca.markets"
NEW_YORK = ZoneInfo("America/New_York")
TERMINAL = frozenset({"canceled", "filled", "expired", "rejected", "replaced", "done_for_day"})


class NotPaper(ValueError):
    """An Alpaca client pointed anywhere but the paper API."""


class Refused(RuntimeError):
    """A 4xx other than a 429: Alpaca read the request and said no, so it did nothing."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ProviderDown(RuntimeError):
    """The provider did not answer: a connection error, a timeout or a 5xx, after every retry (an outage or its
    maintenance window). A 4xx is the request's own fault and stays a plain RuntimeError."""


def blank_row(broker_name: str, paper: bool) -> dict:
    return {"broker": broker_name, "paper": paper, "status": None, "currency": None, "equity": None, "cash": None,
            "buying_power": None, "positions": None, "error": None}


class AlpacaPaper:
    venue = "alpaca_paper"
    resting = frozenset({"pending_new", "accepted", "new"})
    terminal = TERMINAL

    def __init__(self, cfg: dict, key_id: str, secret: str, session=None, sleep=None):
        url = urlparse(cfg["base_url"])
        if url.scheme != "https" or url.hostname != PAPER_HOST:
            raise NotPaper(f"refusing {cfg['base_url']}: this client runs on the Alpaca paper API only")
        self.headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.sleep = sleep or time.sleep
        self.api = Api(self.venue, cfg, session, self.sleep)

    def call(self, method: str, path: str, body: dict | None = None, params: dict | None = None):
        r = self.api.request(method, path, params, body, headers=self.headers)
        if r.status_code >= 400:
            message = f"alpaca paper {method} {path}: HTTP {r.status_code}: {str(r.text)[:300]}"
            raise Refused(r.status_code, message) if r.status_code < 500 and r.status_code != 429 else RuntimeError(message)
        return r.json() if r.status_code != 204 else None

    def account(self) -> dict:
        return self.call("GET", "/v2/account")

    def positions(self) -> list[Position]:
        return [Position(p["symbol"], num(p["qty"]), num(p.get("cost_basis"))) for p in self.call("GET", "/v2/positions")]

    def fills(self) -> list[Fill]:
        acts = self.call("GET", "/v2/account/activities/FILL", params={"direction": "desc", "page_size": 100})
        return [Fill(a["order_id"], a["symbol"], when(a["transaction_time"]),
                     num(a["qty"]) * (-1 if a["side"] == "sell" else 1), num(a["price"])) for a in acts]

    def place(self, ticker: str, price: float, count: int, client_id: str) -> dict:
        o = self.call("POST", "/v2/orders", {
            "symbol": ticker, "qty": str(count), "side": "buy", "type": "limit", "time_in_force": "day",
            "limit_price": f"{price:.2f}", "client_order_id": client_id})
        return {"order_id": o["id"]}

    def takes_close_orders(self, now: dt.datetime) -> bool:
        """Whether a market-on-close order sent at `now` is accepted: from 15:50 to 19:00 New York it is refused, and
        after 19:00 it waits for the next session (https://docs.alpaca.markets/docs/orders-at-alpaca, read 2027-01-02)."""
        return not dt.time(15, 50) <= now.astimezone(NEW_YORK).time() < dt.time(19)

    def market_on_close(self, ticker: str, qty: int, client_id: str) -> dict:
        """Buy `qty` whole shares in the next closing auction, or sell them when it is negative; the order as placed."""
        return self.call("POST", "/v2/orders", {
            "symbol": ticker, "qty": str(abs(qty)), "side": "buy" if qty > 0 else "sell", "type": "market",
            "time_in_force": "cls", "client_order_id": client_id})

    def order(self, order_id: str) -> dict:
        return self.call("GET", f"/v2/orders/{order_id}")

    def order_by_client_id(self, client_id: str) -> dict | None:
        """The order we gave this id, None when Alpaca never received one."""
        try:
            return self.call("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_id})
        except Refused as e:
            if e.status == 404:
                return None
            raise

    def cancel(self, order_id: str, ticker: str) -> None:
        self.call("DELETE", f"/v2/orders/{order_id}")
        await_terminal(self, order_id, self.sleep)


class AlpacaData:
    """Alpaca market data, GET only, on the paper key: daily bars for US stocks and ETFs, the prices lab/inputs/calls.py
    scores calls on. It refuses any host but the data API's and any method but GET before a request leaves, so the key
    it carries can only read prices from here, never place an order."""

    venue = "alpaca_data"
    host = DATA_HOST

    def __init__(self, cfg: dict, key_id: str, secret: str, session=None, sleep=None):
        https_host(cfg, self.host)
        self.headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.feed = cfg["feed"]
        self.api = Api(self.venue, cfg, session, sleep)

    def call(self, method: str, path: str, params: dict | None = None):
        if method != "GET":
            raise ValueError(f"refusing {method} {path}: this client sends GET only")
        try:
            r = self.api.request("GET", path, params, headers=self.headers)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ProviderDown(f"alpaca data GET {path}: {type(e).__name__}") from e
        if r.status_code >= 500:
            raise ProviderDown(f"alpaca data GET {path}: HTTP {r.status_code}: {str(r.text)[:300]}")
        if r.status_code >= 400:
            raise RuntimeError(f"alpaca data GET {path}: HTTP {r.status_code}: {str(r.text)[:300]}")
        return r.json()

    def closes(self, symbols: list[str], start: dt.date,
               end: dt.datetime | None = None) -> dict[str, list[tuple[dt.date, float]]]:
        """Each symbol's split- and dividend-adjusted daily closes from start, oldest first, as (session date, close).
        A read during the session passes `end` at least 15 minutes ago, the newest SIP data the Basic plan serves."""
        out: dict[str, list[tuple[dt.date, float]]] = {s: [] for s in symbols}
        params = {"symbols": ",".join(symbols), "timeframe": "1Day", "start": start.isoformat(), "adjustment": "all",
                  "feed": self.feed, "limit": 10000} | ({} if end is None else {"end": end.isoformat()})
        while True:
            page = self.call("GET", "/v2/stocks/bars", params)
            for sym, bars in (page.get("bars") or {}).items():
                out.setdefault(sym, []).extend((dt.date.fromisoformat(b["t"][:10]), float(b["c"])) for b in bars)
            if not page.get("next_page_token"):
                return {s: sorted(v) for s, v in out.items()}
            params = {**params, "page_token": page["next_page_token"]}


class RobinhoodCrypto:
    """The Robinhood Crypto Trading API, GET only. Each request signs api_key + timestamp + path(+query) + method + body
    with the Ed25519 key whose public half the person registered; a timestamp is good for 30 s."""

    venue = "robinhood_crypto"
    host = "trading.robinhood.com"

    def __init__(self, cfg: dict, api_key: str, private_key_b64: str, session=None, clock=None, sleep=None):
        https_host(cfg, self.host)
        self.api_key = api_key
        self.key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64)[:32])
        self.quote = cfg["quote"]
        self.api = Api(self.venue, cfg, session, sleep)
        self.clock = clock or time.time

    def signed(self, path: str) -> dict:
        ts = str(int(self.clock()))
        sig = self.key.sign(f"{self.api_key}{ts}{path}GET".encode())
        return {"x-api-key": self.api_key, "x-timestamp": ts, "x-signature": base64.b64encode(sig).decode()}

    def get(self, path: str):
        r = self.api.request("GET", path, headers=lambda _: self.signed(path), label=path.split("?")[0])
        if r.status_code >= 400:
            raise RuntimeError(f"robinhood GET {path.split('?')[0]}: HTTP {r.status_code}: {str(r.text)[:300]}")
        return r.json()

    def holdings(self) -> list[dict]:
        out, path = [], "/api/v1/crypto/trading/holdings/"
        while path:
            page = self.get(path)
            out += page["results"]
            nxt = urlparse(page.get("next") or "")
            if nxt.path and nxt.hostname != self.host:
                raise RuntimeError(f"robinhood: next page on {nxt.hostname}, not {self.host}")
            path = nxt.path + (f"?{nxt.query}" if nxt.query else "") if nxt.path else None
        return out

    def prices(self, assets: list[str]) -> dict[str, float]:
        if not assets:
            return {}
        q = "&".join(f"symbol={a}-{self.quote}" for a in assets)
        return {p["symbol"]: num(p["price"]) for p in self.get(f"/api/v1/crypto/marketdata/best_bid_ask/?{q}")["results"]}

    def read(self) -> list[dict]:
        """One row: cash is buying power, equity adds each holding at the best bid/ask midpoint."""
        row = blank_row(self.venue, False)
        try:
            a = self.get("/api/v1/crypto/trading/accounts/")
            held = {h["asset_code"]: num(h["total_quantity"]) for h in self.holdings() if num(h["total_quantity"])}
            px = self.prices(sorted(held))
            row.update(status=a["status"], currency=a["buying_power_currency"], cash=num(a["buying_power"]),
                       buying_power=num(a["buying_power"]), positions=len(held))
            missing = [k for k in sorted(held) if f"{k}-{self.quote}" not in px]
            if missing:
                row["error"] = f"robinhood: no {self.quote} price for {', '.join(missing)}"
            else:
                row["equity"] = row["cash"] + sum(q * px[f"{k}-{self.quote}"] for k, q in held.items())
        except RuntimeError as e:
            row["error"] = str(e)
        except KeyError as e:
            row["error"] = f"robinhood: no field {e}"
        except requests.RequestException as e:
            row["error"] = f"robinhood: {type(e).__name__}"
        return [row]


class SnapTrade:
    """SnapTrade with a Personal API key, GET only: the accounts the person connected (Fidelity) through a read
    connection. Each request carries clientId and timestamp in the query and a Signature header, the base64
    HMAC-SHA256 under the consumer key of the canonical JSON {content, path, query}. Its data refreshes once a day."""

    host = "api.snaptrade.com"

    venue = "snaptrade"

    def __init__(self, cfg: dict, client_id: str, consumer_key: str, session=None, clock=None, sleep=None):
        https_host(cfg, self.host)
        self.client_id, self.consumer_key = client_id, consumer_key
        self.api = Api(self.venue, cfg, session, sleep)
        self.clock = clock or time.time

    def signed(self, path: str, query: dict) -> dict:
        """The query is encoded as requests sends it, so the signature covers the bytes on the wire."""
        body = json.dumps({"content": None, "path": path, "query": urlencode(query)}, separators=(",", ":"),
                          sort_keys=True)
        return {"Signature": base64.b64encode(hmac.new(self.consumer_key.encode(), body.encode(),
                                                       hashlib.sha256).digest()).decode()}

    def get(self, path: str):
        r = self.api.request("GET", path, lambda: {"clientId": self.client_id, "timestamp": int(self.clock())},
                             headers=lambda q: self.signed(path, q))
        if r.status_code >= 400:
            raise RuntimeError(f"snaptrade GET {path}: HTTP {r.status_code}: {str(r.text)[:300]}")
        return r.json()

    @staticmethod
    def name(a: dict) -> str:
        """institution_account-name_last4, lower case, so two accounts at one broker stay apart."""
        raw = f"{a['institution_name']} {a.get('name') or ''} {str(a.get('number') or '')[-4:]}"
        return re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")

    def read(self) -> list[dict]:
        """One row per connected account, its total value as SnapTrade last synced it."""
        try:
            accounts = self.get("/accounts")
        except RuntimeError as e:
            return [{**blank_row("snaptrade", False), "error": str(e)}]
        except requests.RequestException as e:
            return [{**blank_row("snaptrade", False), "error": f"snaptrade: {type(e).__name__}"}]
        rows = []
        for a in accounts:
            row = blank_row(self.name(a), bool(a.get("is_paper")))
            total = (a.get("balance") or {}).get("total")
            row["status"] = a.get("status")
            if total:
                row.update(currency=total["currency"], equity=num(total["amount"]))
            else:
                row["error"] = "snaptrade: no total balance for this account"
            rows.append(row)
        return rows


class KrakenRead:
    """Kraken spot balances with the person's full-permission key; this client permits only balance reads. Every private call is a POST signed with API-Sign, the base64
    HMAC-SHA512 under the base64-decoded secret of path + SHA256(nonce + body), the body JSON with a nonce in
    nanoseconds that rises on every request, retries included (docs.kraken.com/api/docs/guides/spot-rest-auth)."""

    venue = "kraken"
    host = "api.kraken.com"
    # The only paths this client sends, both reads: Balance for cash and holdings, TradeBalance for the account valued
    # in USD (eb, every asset at Kraken's own price). An order path is not here, so it raises before it is sent.
    READS = frozenset({"/0/private/Balance", "/0/private/TradeBalance"})
    FIAT = "ZUSD"
    # Kraken's own faults, sent as HTTP 200; its guide says to retry both with backoff
    # (read 2026-12-22, https://docs.kraken.com/api/docs/guides/spot-errors).
    FAULTS = frozenset({"EGeneral:Internal error", "EService:Unavailable"})

    def __init__(self, cfg: dict, api_key: str, secret_b64: str, session=None, clock=None, sleep=None):
        https_host(cfg, self.host)
        self.api_key, self.secret = api_key, base64.b64decode(secret_b64)
        self.api = Api(self.venue, cfg, session, sleep, reads=self.READS,
                       fault=lambda r: not self.FAULTS.isdisjoint(r.json().get("error") or ()))
        self.clock = clock or time.time
        self.nonce = 0

    def post(self, path: str, fields: dict | None = None) -> dict:
        if path not in self.READS:
            raise ValueError(f"refusing {path}: this client reads {sorted(self.READS)} only")
        sent: dict = {}

        def body():
            # Nanoseconds: Kraken refuses a nonce under the highest the key has seen, and kraken-read had already
            # been used at nanosecond scale (2026-11-12), so a millisecond nonce is refused for good.
            self.nonce = max(self.nonce + 1, int(self.clock() * 1_000_000_000))
            sent["body"] = {"nonce": str(self.nonce), **(fields or {})}
            return sent["body"]

        def headers(_):
            data = json.dumps(sent["body"])  # the bytes requests sends for json=
            digest = hashlib.sha256((sent["body"]["nonce"] + data).encode()).digest()
            sig = hmac.new(self.secret, path.encode() + digest, hashlib.sha512).digest()
            return {"API-Key": self.api_key, "API-Sign": base64.b64encode(sig).decode()}

        r = self.api.request("POST", path, body=body, headers=headers)
        if r.status_code >= 400:
            raise RuntimeError(f"kraken POST {path}: HTTP {r.status_code}: {str(r.text)[:300]}")
        out = r.json()
        if out.get("error"):
            raise RuntimeError(f"kraken POST {path}: {', '.join(out['error'])[:300]}")
        return out["result"]

    def read(self) -> list[dict]:
        """One row: cash is the USD balance, equity Kraken's own USD valuation of the whole account, positions the
        other assets held."""
        row = blank_row(self.venue, False)
        try:
            held = {k: num(v) for k, v in self.post("/0/private/Balance").items() if num(v)}
            total = self.post("/0/private/TradeBalance", {"asset": self.FIAT})
            row.update(status="open", currency="USD", cash=held.get(self.FIAT, 0.0), equity=num(total["eb"]),
                       positions=len([k for k in held if k != self.FIAT]))
        except RuntimeError as e:
            row["error"] = str(e)
        except KeyError as e:
            row["error"] = f"kraken: no field {e}"
        except requests.RequestException as e:
            row["error"] = f"kraken: {type(e).__name__}"
        return [row]


def polymarket_us(client: PolymarketUSRead) -> list[dict]:
    """One row read through lab/events/polymarket.py PolymarketUSRead: cash is the currency's balance, equity adds
    the notional of every position, positions counts the markets with a net position. An account with no balance
    entry yet (never funded) reads as zero."""
    row = blank_row(client.venue, False)
    try:
        balances = client.balances()
        bal = next((b for b in balances if b["currency"] == client.currency), None)
        if bal is None and balances:
            raise RuntimeError(f"polymarket_us: no {client.currency} balance among {[b['currency'] for b in balances]}")
        bal = bal or {}
        pos = client.positions()
        held = [p for p in pos["positions"].values() if num(p.get("netPosition"))]
        cash, notional = num(bal.get("currentBalance")) or 0.0, num(bal.get("assetNotional")) or 0.0
        row.update(status="open", currency=client.currency, cash=cash, equity=cash + notional,
                   buying_power=num(bal.get("buyingPower")) or 0.0, positions=len(held))
        if not pos.get("eof", True):
            row["error"] = "polymarket_us: positions span more than one page, so the count is short"
    except RuntimeError as e:
        row["error"] = str(e)
    except KeyError as e:
        row["error"] = f"polymarket_us: no field {e}"
    except requests.RequestException as e:
        row["error"] = f"polymarket_us: {type(e).__name__}"
    return [row]


class TastytradeRead:
    """Tastytrade over OAuth2, GET only past the token. Each read trades the refresh token (it never expires and is
    not rotated) for a 15-minute access token, asking for the `read` scope alone so the token this client holds
    cannot trade even when the grant can; every request sends a User-Agent or it is refused
    (developer.tastytrade.com/docs/authentication/oauth2). Repeated failed logins block the IP for about 8 hours,
    so a refused token exchange (a 4xx) is never retried; one the server failed to answer (a 5xx, a timeout) is, as
    their guide says (READS)."""

    venue = "tastytrade"
    host = "api.tastyworks.com"
    READS = frozenset({"/oauth/token"})   # the only POST: it returns a token and touches no account
    AGENT = "trader-lab-broker/1"

    def __init__(self, cfg: dict, client_id: str, client_secret: str, refresh_token: str, session=None, sleep=None):
        https_host(cfg, self.host)
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.api = Api(self.venue, cfg, session, sleep, reads=self.READS)
        self.token = None

    def login(self) -> None:
        body = {"grant_type": "refresh_token", "refresh_token": self.refresh_token, "client_id": self.client_id,
                "client_secret": self.client_secret, "scope": "read"}
        r = self.api.request("POST", "/oauth/token", body=body, headers={"User-Agent": self.AGENT})
        if r.status_code >= 400:
            raise RuntimeError(f"tastytrade POST /oauth/token: HTTP {r.status_code}: {str(r.text)[:300]}")
        self.token = r.json()["access_token"]

    def get(self, path: str, label: str) -> dict:
        r = self.api.request("GET", path, headers={"User-Agent": self.AGENT, "Authorization": f"Bearer {self.token}"},
                             label=label)
        if r.status_code >= 400:
            raise RuntimeError(f"tastytrade GET {label}: HTTP {r.status_code}: {str(r.text)[:300]}")
        return r.json()["data"]

    @staticmethod
    def name(number: str) -> str:
        """tastytrade_<last4>, so the two accounts stay apart and the full number never reaches a row."""
        return f"tastytrade_{number[-4:]}"

    def read(self) -> list[dict]:
        """One row per account: cash is the cash balance, equity the net liquidating value, buying power the equity
        buying power, positions the open positions. A failed login or account list is one row with the error."""
        try:
            self.login()
            accounts = [i["account"] for i in self.get("/customers/me/accounts", "/customers/me/accounts")["items"]]
        except RuntimeError as e:
            return [{**blank_row(self.venue, False), "error": str(e)}]
        except KeyError as e:
            return [{**blank_row(self.venue, False), "error": f"tastytrade: no field {e}"}]
        except requests.RequestException as e:
            return [{**blank_row(self.venue, False), "error": f"tastytrade: {type(e).__name__}"}]
        rows = []
        for a in accounts:
            n = a["account-number"]
            row = blank_row(self.name(n), False)
            try:
                bal = self.get(f"/accounts/{n}/balances", "/accounts/{n}/balances")
                pos = self.get(f"/accounts/{n}/positions", "/accounts/{n}/positions")["items"]
                row.update(status="closed" if a.get("is-closed") else "open", currency=bal["currency"],
                           cash=num(bal["cash-balance"]), equity=num(bal["net-liquidating-value"]),
                           buying_power=num(bal["equity-buying-power"]), positions=len(pos))
            except RuntimeError as e:
                row["error"] = str(e)
            except KeyError as e:
                row["error"] = f"tastytrade: no field {e}"
            except requests.RequestException as e:
                row["error"] = f"tastytrade: {type(e).__name__}"
            rows.append(row)
        return rows


class TastytradeSandbox:
    """The Tastytrade cert sandbox, the drill's Orders client (lab/stages/drill.py). It refuses any host but the
    sandbox's, so no config can point it at the real accounts, and it reads its own env, a sandbox OAuth app and
    grant that cannot mint production tokens (developer.tastytrade.com/docs/sandbox). Like TastytradeRead it trades the
    refresh token for a 15-minute access token, asking for `trade` here, and sends a User-Agent on every request.
    It drills the first open sandbox account. Statuses are lower-cased with `_` for a space, and Cancelled becomes the
    drill's `canceled` (order lifecycle: developer.tastytrade.com/docs/concepts/order-lifecycle)."""

    venue = "tastytrade_sandbox"
    host = "api.cert.tastyworks.com"
    AGENT = TastytradeRead.AGENT
    resting = frozenset({"received", "routed", "in_flight", "live"})
    terminal = frozenset({"canceled", "filled", "rejected", "expired", "removed", "partially_removed"})

    def __init__(self, cfg: dict, client_id: str, client_secret: str, refresh_token: str, session=None, sleep=None):
        https_host(cfg, self.host)
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.sleep = sleep or time.sleep
        self.api = Api(self.venue, cfg, session, self.sleep, reads=TastytradeRead.READS)
        self.token = self.account = None

    def call(self, method: str, path: str, body: dict | None = None, label: str | None = None):
        headers = {"User-Agent": self.AGENT} | ({"Authorization": f"Bearer {self.token}"} if self.token else {})
        r = self.api.request(method, path, body=body, headers=headers, label=label)
        if r.status_code >= 400:
            raise RuntimeError(f"tastytrade sandbox {method} {label or path}: HTTP {r.status_code}: {str(r.text)[:300]}")
        return r.json()

    def ready(self) -> str:
        """The account number to drill, logging in on first use."""
        if self.account is None:
            self.token = self.call("POST", "/oauth/token", {
                "grant_type": "refresh_token", "refresh_token": self.refresh_token, "client_id": self.client_id,
                "client_secret": self.client_secret, "scope": "trade"})["access_token"]
            items = self.call("GET", "/customers/me/accounts")["data"]["items"]
            self.account = next(i["account"]["account-number"] for i in items if not i["account"].get("is-closed"))
        return self.account

    @staticmethod
    def word(status: str) -> str:
        s = status.lower().replace(" ", "_")
        return "canceled" if s == "cancelled" else s

    def place(self, ticker: str, price: float, count: int, client_id: str) -> dict:
        n = self.ready()
        o = self.call("POST", f"/accounts/{n}/orders", {
            "time-in-force": "Day", "order-type": "Limit", "price": f"{price:.2f}", "price-effect": "Debit",
            "external-identifier": client_id,
            "legs": [{"instrument-type": "Equity", "symbol": ticker, "quantity": count, "action": "Buy to Open"}]},
            label="/accounts/{n}/orders")
        return {"order_id": str(o["data"]["order"]["id"])}

    def order(self, order_id: str) -> dict:
        o = self.call("GET", f"/accounts/{self.ready()}/orders/{order_id}", label="/accounts/{n}/orders/{id}")["data"]
        return {"status": self.word(o["status"])}

    def cancel(self, order_id: str, ticker: str) -> None:
        self.call("DELETE", f"/accounts/{self.ready()}/orders/{order_id}", label="/accounts/{n}/orders/{id}")
        await_terminal(self, order_id, self.sleep)


def read(client: AlpacaPaper) -> dict:
    row = blank_row(client.venue, True)
    try:
        a = client.account()
        row.update(status=a["status"], currency=a["currency"], equity=num(a["equity"]), cash=num(a["cash"]),
                   buying_power=num(a["buying_power"]), positions=len(client.positions()))
    except RuntimeError as e:
        row["error"] = str(e)
    except KeyError as e:
        row["error"] = f"alpaca paper: no field {e}"
    except requests.RequestException as e:
        row["error"] = f"alpaca paper: {type(e).__name__}"
    return row


def store(conn, row: dict, now: dt.datetime) -> None:
    conn.execute("INSERT INTO broker_balances (broker, read_at, paper, status, currency, equity, cash, buying_power,"
                 " positions, error) VALUES (%(broker)s, %(read_at)s, %(paper)s, %(status)s, %(currency)s, %(equity)s,"
                 " %(cash)s, %(buying_power)s, %(positions)s, %(error)s)", {**row, "read_at": now})


def sources(session=None, sleep=None) -> list:
    """Every read source whose keys are set, as a callable returning rows."""
    cfg = tomllib.loads(CONFIG.read_text())
    env = os.environ.get
    out = []
    if env("ALPACA_PAPER_KEY_ID") and env("ALPACA_PAPER_SECRET_KEY"):
        c = AlpacaPaper(cfg["alpaca"], env("ALPACA_PAPER_KEY_ID"), env("ALPACA_PAPER_SECRET_KEY"), session, sleep)
        out.append(lambda: [read(c)])
    if env("ROBINHOOD_API_KEY") and env("ROBINHOOD_PRIVATE_KEY"):
        out.append(RobinhoodCrypto(cfg["robinhood"], env("ROBINHOOD_API_KEY"), env("ROBINHOOD_PRIVATE_KEY"), session,
                                   sleep=sleep).read)
    if env("SNAPTRADE_CLIENT_ID") and env("SNAPTRADE_CONSUMER_KEY"):
        out.append(SnapTrade(cfg["snaptrade"], env("SNAPTRADE_CLIENT_ID"), env("SNAPTRADE_CONSUMER_KEY"), session,
                             sleep=sleep).read)
    if env("KRAKEN_API_KEY") and env("KRAKEN_API_SECRET"):
        out.append(KrakenRead(cfg["kraken"], env("KRAKEN_API_KEY"), env("KRAKEN_API_SECRET"), session,
                              sleep=sleep).read)
    if env("POLYMARKET_US_KEY_ID") and env("POLYMARKET_US_SECRET_KEY"):
        pm = PolymarketUSRead(cfg["polymarket_us"], env("POLYMARKET_US_KEY_ID"), env("POLYMARKET_US_SECRET_KEY"),
                              session, sleep=sleep)
        out.append(lambda: polymarket_us(pm))
    if env("TASTYTRADE_CLIENT_ID") and env("TASTYTRADE_CLIENT_SECRET") and env("TASTYTRADE_REFRESH_TOKEN"):
        out.append(TastytradeRead(cfg["tastytrade"], env("TASTYTRADE_CLIENT_ID"), env("TASTYTRADE_CLIENT_SECRET"),
                                  env("TASTYTRADE_REFRESH_TOKEN"), session, sleep=sleep).read)
    return out


DRILLS = {"alpaca": ("ALPACA_PAPER_KEY_ID", "ALPACA_PAPER_SECRET_KEY"),
          "tastytrade_sandbox": ("TASTYTRADE_SANDBOX_CLIENT_ID", "TASTYTRADE_SANDBOX_CLIENT_SECRET",
                                 "TASTYTRADE_SANDBOX_REFRESH_TOKEN")}


def drill_client(venue: str, cfg: dict, keys: list[str], session=None, sleep=None):
    if venue == "alpaca":
        return AlpacaPaper(cfg, *keys, session, sleep)
    return TastytradeSandbox(cfg, *keys, session, sleep)


def main(argv: list[str] | None = None, session=None, sleep=None) -> int:
    ap = argparse.ArgumentParser(prog="lab.money.broker")
    ap.add_argument("cmd", choices=("read", "drill"))
    ap.add_argument("venue", nargs="?", choices=tuple(DRILLS), default="alpaca", help="drill only")
    a = ap.parse_args(argv)
    if a.cmd == "drill":
        names = DRILLS[a.venue]
        keys = [os.environ.get(k) for k in names]
        if not all(keys):
            print(f"broker: no {' and '.join(names)}", flush=True)
            return 2
        cfg = tomllib.loads(CONFIG.read_text())[a.venue]
        with connect(autocommit=True) as conn:
            row = rest_and_cancel(conn, drill_client(a.venue, cfg, keys, session, sleep), cfg["drill_symbol"],
                                  cfg["drill_price"])
        print(f"broker: drill {row}", flush=True)
        return 0 if row["error"] is None else 1
    found = sources(session, sleep)
    if not found:
        print("broker: no broker keys set (Alpaca paper, Robinhood, SnapTrade, Kraken, Polymarket US, Tastytrade)", flush=True)
        return 0
    for src in found:  # stored source by source: a slow provider that runs the job into its deadline costs only its own rows
        rows = src()
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        with connect(autocommit=True) as conn:
            for row in rows:
                store(conn, row, now)
        for row in rows:
            print(f"broker: {row['broker']}: equity {row['equity']} {row['currency']}, {row['positions']} positions, error={row['error']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
