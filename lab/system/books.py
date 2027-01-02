"""The books: an account (accounts.toml) plus any changed settings (books.toml), turned into the Registry and Book the
engine takes. The one place an account's terms meet the instruments; the engine and the simulator know no account.

    accounts.toml      what an account may hold and whether it may short
    books.toml         one row per paper book: an account, and any of the settings it changes

Config fails loudly: an unknown key, account or class, or a missing one, stops the load with the row's name. Pure apart
from reading the files, as instruments.py is: no database, no network, no broker.
"""

import dataclasses
import tomllib
from dataclasses import dataclass
from pathlib import Path

from lab.core import config, risk
from lab.system.engine import Book
from lab.system.instruments import CLASSES, Registry, load_registry

ACCOUNTS = Path(__file__).resolve().parent / "accounts.toml"
BOOKS = Path(__file__).resolve().parent / "books.toml"
MAIN = "main"  # the book the real-money gates read
SETTINGS = ("buffer", "exposure_cap", "max_std_cost", "min_blocks")
ACCOUNT_KEYS = {"capital", "class", "short"}


@dataclass(frozen=True)
class Account:
    name: str
    capital: float
    classes: frozenset[str]
    short: bool


@dataclass(frozen=True)
class Spec:
    """One book as the engine runs it: its account, the registry that account may trade and the book's settings."""
    name: str
    account: Account
    registry: Registry
    book: Book


def _table(raw: dict, key: str, path: Path) -> dict:
    table = raw.get(key)
    if not isinstance(table, dict):
        raise ValueError(f"{path.name}: no [{key}] table")
    return table


def _exact(name: str, row: dict, keys: set[str], path: Path) -> None:
    if set(row) != keys:
        raise ValueError(f"{path.name} {name}: keys must be exactly {sorted(keys)}, not {sorted(row)}")


def load_accounts(path: Path = ACCOUNTS) -> dict[str, Account]:
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"account"}:
        raise ValueError(f"{path.name}: only [account.<name>] tables, not {sorted(set(raw) - {'account'})}")
    out = {}
    for name, row in _table(raw, "account", path).items():
        _exact(f"account {name}", row, ACCOUNT_KEYS, path)
        classes = frozenset(row["class"])
        if not classes or not classes <= CLASSES:
            raise ValueError(f"{path.name} account {name}: class must be a non-empty subset of {sorted(CLASSES)}")
        if not isinstance(row["short"], bool) or not float(row["capital"]) > 0:
            raise ValueError(f"{path.name} account {name}: short is true or false and capital positive")
        out[name] = Account(name, float(row["capital"]), classes, row["short"])
    return out


def holdable(registry: Registry, account: Account) -> Registry:
    """The registry as the account sees it: only its classes, and no short where the account may not short."""
    return Registry({n: dataclasses.replace(i, can_short=i.can_short and account.short)
                     for n, i in registry.instruments.items() if i.asset_class in account.classes}, registry.groups)


def load_books(registry: Registry | None = None, path: Path = BOOKS, accounts: Path = ACCOUNTS,
               gates: Path = config.CONFIG) -> dict[str, Spec]:
    """Every book of books.toml, checked, in file order."""
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"defaults", "run", "book"}:
        raise ValueError(f"{path.name}: the tables are [defaults], [run] and [book.<name>], not {sorted(raw)}")
    defaults = _table(raw, "defaults", path)
    if set(defaults) != set(SETTINGS):
        raise ValueError(f"{path.name} [defaults]: keys must be exactly {sorted(SETTINGS)}, not {sorted(defaults)}")
    known, registry = load_accounts(accounts), registry or load_registry()
    vol_target = risk.book_vol_target(config.load_config(gates)["risk"])
    out = {}
    for name, row in _table(raw, "book", path).items():
        extra = set(row) - {"account", *SETTINGS}
        if extra or "account" not in row:
            raise ValueError(f"{path.name} book {name}: an `account` and any of {sorted(SETTINGS)}, not {sorted(row)}")
        if row["account"] not in known:
            raise ValueError(f"{path.name} book {name}: account {row['account']!r} is not in {accounts.name}")
        account = known[row["account"]]
        s = {k: float(row.get(k, defaults[k])) for k in SETTINGS}
        out[name] = Spec(name, account, holdable(registry, account),
                         Book(account.capital, vol_target, s["buffer"], s["exposure_cap"], s["max_std_cost"], s["min_blocks"]))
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
