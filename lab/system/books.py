"""The books: an account (accounts.toml) plus any changed settings (books.toml), turned into the Registry and Book the
engine takes. The one place an account's terms meet the instruments; the engine and the simulator know no account.

    accounts.toml      what an account may hold and whether it may short
    books.toml         one row per paper book: an account, its note, and any of the settings it changes

Config fails loudly: an unknown key, account or class, or a missing one, stops the load with the row's name. Pure apart
from reading the files, as instruments.py is: no database, no network, no broker.
"""

import dataclasses
import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

from lab.core import config, risk
from lab.system.engine import Book
from lab.system.instruments import CLASSES, Registry, load_registry
from lab.system.rules import RULES, RuleSet, load_rules

ACCOUNTS = Path(__file__).resolve().parent / "accounts.toml"
BOOKS = Path(__file__).resolve().parent / "books.toml"
MAIN = "main"  # the book the real-money gates read
SETTINGS = ("buffer", "exposure_cap", "max_std_cost", "min_blocks")
KEYS = (*SETTINGS, "short", "trial", "weights")  # every key a book may change, and so every key [defaults] has
ROW = {"account", "note"}  # what every book row must say for itself
ACCOUNT_KEYS = {"class", "short"}
TERMS = {"cost_bps", "block", "min_order", "sell_bps"}
ACCOUNT_OPTIONS = {"capital", "balance", "instruments", "orders", *TERMS}


@dataclass(frozen=True)
class Account:
    name: str
    capital: float | None
    classes: frozenset[str]
    short: bool
    balance: str = ""
    instruments: tuple[str, ...] = ()
    orders: str = "simulation"
    terms: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class Spec:
    """One book as the engine runs it: its account, the registry that account may trade, the rules at the book's weights
    and the book's settings. `trial` is whether the book is a variant, one more try the deflated Sharpe counts;
    `note` is the line a page shows for it."""
    name: str
    note: str
    account: Account
    registry: Registry
    rules: RuleSet
    book: Book
    trial: bool


def _table(raw: dict, key: str, path: Path) -> dict:
    table = raw.get(key)
    if not isinstance(table, dict):
        raise ValueError(f"{path.name}: no [{key}] table")
    return table


def _number(value, label: str) -> float:
    try:
        if isinstance(value, bool):
            raise TypeError("boolean")
        return float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{label}: expected a number") from e


def load_accounts(path: Path = ACCOUNTS) -> dict[str, Account]:
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"account"}:
        raise ValueError(f"{path.name}: only [account.<name>] tables, not {sorted(set(raw) - {'account'})}")
    out = {}
    for name, row in _table(raw, "account", path).items():
        if not isinstance(row, dict):
            raise ValueError(f"{path.name} account {name}: expected a table")
        if not ACCOUNT_KEYS <= set(row) or set(row) - ACCOUNT_KEYS - ACCOUNT_OPTIONS:
            raise ValueError(f"{path.name} account {name}: unknown or missing keys")
        if ("capital" in row) == ("balance" in row):
            raise ValueError(f"{path.name} account {name}: exactly one of capital or balance is required")
        if not isinstance(row["class"], list) or any(not isinstance(c, str) for c in row["class"]):
            raise ValueError(f"{path.name} account {name}: class must be a list of names")
        classes = frozenset(row["class"])
        if not classes or not classes <= CLASSES:
            raise ValueError(f"{path.name} account {name}: class must be a non-empty subset of {sorted(CLASSES)}")
        capital = _number(row["capital"], f"{path.name} account {name}") if "capital" in row else None
        if not isinstance(row["short"], bool) or (capital is not None and (not math.isfinite(capital) or capital <= 0)):
            raise ValueError(f"{path.name} account {name}: short is true or false and capital positive")
        balance = row.get("balance", "")
        if capital is None and (not isinstance(balance, str) or not balance or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_*" for c in balance)
                                or "*" in balance[:-1]):
            raise ValueError(f"{path.name} account {name}: balance must be a nonempty pattern")
        selected = row.get("instruments", [])
        if not isinstance(selected, list) or any(not isinstance(n, str) for n in selected) or len(set(selected)) != len(selected):
            raise ValueError(f"{path.name} account {name}: instruments must be unique names")
        terms = {k: _number(row[k], f"{path.name} account {name} {k}") for k in TERMS if k in row}
        if any(not math.isfinite(v) or v < 0 or (k == "block" and v == 0) for k, v in terms.items()):
            raise ValueError(f"{path.name} account {name}: invalid order terms")
        orders = row.get("orders", "simulation")
        if orders not in {"simulation", "person", "paper_api"}:
            raise ValueError(f"{path.name} account {name}: unknown orders mode")
        out[name] = Account(name, capital, classes, row["short"], balance, tuple(selected), orders, tuple(terms.items()))
    return out


def holdable(registry: Registry, account: Account, short: bool = True) -> Registry:
    """The registry as the account sees it: only its classes, and no short where the account or the book may not short.
    Every other instrument is `closing`, at the account's terms: a book that holds one taken off the list trades it to zero."""
    unknown = set(account.instruments) - registry.instruments.keys()
    if unknown:
        raise ValueError(f"account {account.name}: unknown instruments {sorted(unknown)}")
    incompatible = [n for n in account.instruments if registry.instruments[n].asset_class not in account.classes]
    if incompatible:
        raise ValueError(f"account {account.name}: instruments outside permitted classes {incompatible}")
    termed = {n: dataclasses.replace(i, can_short=i.can_short and account.short and short, **dict(account.terms))
              for n, i in registry.instruments.items()}
    selected = {n: i for n, i in termed.items()
                if i.asset_class in account.classes and (not account.instruments or n in account.instruments)}
    underlyings = [i.underlying or i.name for i in selected.values()]
    if len(underlyings) != len(set(underlyings)):
        raise ValueError(f"account {account.name}: more than one instrument for an underlying")
    return Registry(selected, registry.groups, {n: i for n, i in termed.items() if n not in selected})


def load_books(registry: Registry | None = None, path: Path = BOOKS, accounts: Path = ACCOUNTS,
               gates: Path = config.CONFIG, rules: Path = RULES) -> dict[str, Spec]:
    """Every book of books.toml, checked, in file order."""
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"defaults", "run", "book"}:
        raise ValueError(f"{path.name}: the tables are [defaults], [run] and [book.<name>], not {sorted(raw)}")
    defaults = _table(raw, "defaults", path)
    if set(defaults) != set(KEYS):
        raise ValueError(f"{path.name} [defaults]: keys must be exactly {sorted(KEYS)}, not {sorted(defaults)}")
    known, registry, base = load_accounts(accounts), registry or load_registry(), load_rules(rules)
    vol_target = risk.book_vol_target(config.load_config(gates)["risk"])
    out = {}
    for name, row in _table(raw, "book", path).items():
        if not ROW <= set(row) or set(row) - ROW - set(KEYS):
            raise ValueError(f"{path.name} book {name}: {sorted(ROW)} and any of {sorted(KEYS)}, not {sorted(row)}")
        if not isinstance(row["note"], str) or not row["note"].strip():
            raise ValueError(f"{path.name} book {name}: note must be a line of text")
        if not isinstance(row["account"], str) or row["account"] not in known:
            raise ValueError(f"{path.name} book {name}: account {row['account']!r} is not in {accounts.name}")
        account = known[row["account"]]
        try:
            s = {k: _number(row.get(k, defaults[k]), f"{path.name} book {name} {k}") for k in SETTINGS}
        except (ValueError, TypeError) as e:
            raise ValueError(f"{path.name} book {name}: settings must be numbers") from e
        if any(not math.isfinite(v) or v < 0 for v in s.values()) or s["buffer"] >= 1 or s["exposure_cap"] == 0:
            raise ValueError(f"{path.name} book {name}: invalid settings")
        short, trial, weights = (row.get(k, defaults[k]) for k in ("short", "trial", "weights"))
        if not isinstance(short, bool) or not isinstance(trial, bool) or not isinstance(weights, dict):
            raise ValueError(f"{path.name} book {name}: short and trial are true or false, weights a table of rule weights")
        try:
            book_rules = base.reweighted(weights) if weights else base
        except ValueError as e:
            raise ValueError(f"{path.name} book {name}: {e}") from e
        out[name] = Spec(name, row["note"], account, holdable(registry, account, short), book_rules,
                         Book(account.capital, vol_target, s["buffer"], s["exposure_cap"], s["max_std_cost"], s["min_blocks"]),
                         trial)
    sending = [s.account.name for s in out.values() if s.account.orders == "paper_api"]
    if len(set(sending)) != len(sending):
        raise ValueError(f"{path.name}: two books send orders to one account, and each would undo the other's")
    if MAIN not in out:
        raise ValueError(f"{path.name}: the book {MAIN} is required")
    return out


def load_spec(name: str = MAIN, **paths) -> Spec:
    """One book, after the whole file has been checked."""
    books = load_books(**paths)
    if name not in books:
        raise ValueError(f"no book {name}: {sorted(books)}")
    return books[name]


def run_notes(path: Path = BOOKS) -> dict[str, str]:
    """The runs a book has in the result tables, each with its one-line note, in the order a page lists them."""
    return dict(_table(tomllib.loads(path.read_text()), "run", path))
