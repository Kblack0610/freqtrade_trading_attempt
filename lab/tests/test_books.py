"""lab/system/books.py: main is the setup the engine always ran, config that is wrong stops the load with the row's name,
an account's terms change what the book may hold, and no book or account name sits in a branch of the engine's layers."""

import dataclasses
import re
import textwrap
from pathlib import Path

import pytest

from lab.system import books, store
from lab.system.instruments import load_registry

ROOT = Path(__file__).resolve().parents[2]


def files(tmp_path, accounts: str, book: str):
    """An accounts.toml and a books.toml of `accounts` and the book rows `book`, with the shipped defaults and runs."""
    a, b = tmp_path / "accounts.toml", tmp_path / "books.toml"
    a.write_text(textwrap.dedent(accounts))
    head = books.BOOKS.read_text().split("[book.main]")[0]
    b.write_text(head + textwrap.dedent(book))
    return {"path": b, "accounts": a}


MODEL = """
    [account.model]
    capital = 10000.0
    class = ["etf", "crypto"]
    short = true
    instruments = ["SPY", "BTC"]
"""
MAIN = "[book.main]\nnote = \"the setup\"\naccount = \"model\"\n"


def test_main_is_the_book_the_engine_always_ran():
    main = books.load_spec().book
    assert (main.capital, main.buffer, main.exposure_cap, main.max_std_cost, main.min_blocks) == (10_000.0, 0.10, 1.0, 0.01, 4)
    assert main.vol_target == pytest.approx(0.20)
    spec = books.load_spec()
    assert spec.registry.instruments == {n: load_registry().instruments[n] for n in spec.account.instruments}
    assert len(spec.registry.instruments) == 23


def test_a_changed_setting_moves_the_number_the_main_test_reads(tmp_path):
    """The control: the comparison above fails when a setting differs."""
    paths = files(tmp_path, MODEL, MAIN.replace('"model"', '"model"\nbuffer = 0.2'))
    assert books.load_spec(**paths).book != books.load_spec().book


def test_an_account_that_may_not_short_or_hold_a_class_narrows_the_registry(tmp_path):
    paths = files(tmp_path, MODEL + """
        [account.longs]
        capital = 5000.0
        class = ["etf"]
        short = false
    """, MAIN + '[book.longs]\nnote = "n"\naccount = "longs"\n')
    spec = books.load_spec("longs", **paths)
    full = load_registry()
    assert spec.book.capital == 5000.0
    assert set(spec.registry.instruments) == {n for n, i in full.instruments.items() if i.asset_class == "etf"}
    assert not any(i.can_short for i in spec.registry.instruments.values())
    assert any(i.can_short for i in full.instruments.values())   # the control: the full registry shorts


@pytest.mark.parametrize("accounts, book, word", [
    (MODEL.replace("short = true", "short = true\n    fee = 1"), MAIN, "account model"),
    (MODEL.replace('class = ["etf", "crypto"]', 'class = ["option"]'), MAIN, "account model"),
    (MODEL.replace("short = true", 'short = "yes"'), MAIN, "account model"),
    (MODEL.replace("10000.0", "0"), MAIN, "account model"),
    (MODEL.replace("    capital = 10000.0\n", ""), MAIN, "account model"),
    (MODEL, MAIN + '[book.x]\nnote = "n"\naccount = "nope"\n', "book x"),
    (MODEL, MAIN + '[book.x]\nnote = "n"\naccount = "model"\nweights = 1\n', "book x"),
    (MODEL, MAIN + "[book.x]\n", "book x"),
    (MODEL, MAIN + '[book.x]\naccount = "model"\n', "book x"),
    (MODEL, MAIN + '[book.x]\nnote = " "\naccount = "model"\n', "book x"),
    (MODEL, '[book.other]\nnote = "n"\naccount = "model"\n', "main"),
])
def test_wrong_config_stops_the_load_with_the_rows_name(tmp_path, accounts, book, word):
    with pytest.raises(ValueError, match=word):
        books.load_books(**files(tmp_path, accounts, book))


def test_a_defaults_key_missing_or_unknown_stops_the_load(tmp_path):
    paths = files(tmp_path, MODEL, MAIN)
    text = paths["path"].read_text()
    paths["path"].write_text(text.replace("min_blocks = 4", "min_blocks = 4\nfee = 1"))
    with pytest.raises(ValueError, match="defaults"):
        books.load_books(**paths)
    paths["path"].write_text(text.replace("min_blocks = 4", ""))
    with pytest.raises(ValueError, match="defaults"):
        books.load_books(**paths)


def test_the_runs_are_the_ones_the_result_tables_hold():
    assert tuple(books.run_notes()) == store.RUNS


# One calculation path: a difference between books is a config field every book has, never a branch on a name.
BRANCH = re.compile(r"\b(?:if|elif|while)\b")


def branches_on_a_name(text: str, names: set[str]) -> list[str]:
    """The lines with an `if` that also compare or list one of `names` in quotes (`== "x"`, `in ("x", ...)`, `"x" ==`);
    a value that only shares a book's name, as the action "hold" an order reads, is not a branch."""
    alt = "|".join(re.escape(n) for n in sorted(names))
    quoted = re.compile(rf"(?:(?:==|!=|\bin|[(\[{{,])\s*[\"'](?:{alt})[\"'])|(?:[\"'](?:{alt})[\"']\s*(?:==|!=|\bin\b))")
    return [ln for ln in text.splitlines() if BRANCH.search(ln) and quoted.search(ln)]


def test_no_book_or_account_name_sits_in_a_branch():
    import tomllib
    names = {*tomllib.loads(books.BOOKS.read_text())["book"], *tomllib.loads(books.ACCOUNTS.read_text())["account"]}
    found = []
    for folder in ("lab/system", "lab/money", "web"):
        for path in (ROOT / folder).rglob("*.py"):
            found += [f"{path.relative_to(ROOT)}: {ln.strip()}" for ln in branches_on_a_name(path.read_text(), names)]
    assert not found, found


def test_the_name_scan_catches_a_branch():
    """The control: the scan above fails on a branch that names a book."""
    assert branches_on_a_name('    if book == "main":\n        pass\n', {"main"})
    assert not branches_on_a_name('    rows = load("main")\n', {"main"})
    assert branches_on_a_name('    if kind in ("x", "main"):\n', {"main"})
    assert not branches_on_a_name('    a = "buy" if t > 0 else "hold"\n', {"hold"})   # a value, not a branch


def test_the_variants_are_three_and_each_differs_from_main_in_config_alone():
    specs = books.load_books()
    assert {n for n, s in specs.items() if s.trial} == {"hold", "long_only", "carry"}
    assert not specs["main"].trial
    assert specs["hold"].rules.weights["constant"] == 1.0 and sum(specs["hold"].rules.weights.values()) == 1.0
    assert specs["carry"].rules.weights["carry"] == 0.5
    assert specs["main"].rules.weights["carry"] == 0.0   # the control: carry has no weight in main
    assert not any(i.can_short for i in specs["long_only"].registry.instruments.values())
    assert any(i.can_short for i in specs["main"].registry.instruments.values())
    assert specs["long_only"].rules == specs["main"].rules


@pytest.mark.parametrize("row, word", [
    ('weights = { ewmac16_64 = 0.5 }', "book x"),                        # does not sum to 1
    ('weights = { nope = 1.0 }', "book x"),                              # an unknown rule
    ('weights = { ewmac16_64 = 1.5, carry = -0.5 }', "book x"),          # a negative weight
    ('weights = { ewmac16_64 = 0.5, breakout20 = 0.5 }', "book x"),      # no correlation for the pair
    ('short = "no"', "book x"),
    ('trial = 1', "book x"),
])
def test_a_wrong_variant_row_stops_the_load_with_its_name(tmp_path, row, word):
    with pytest.raises(ValueError, match=word):
        books.load_books(**files(tmp_path, MODEL, MAIN + f'[book.x]\nnote = "n"\naccount = "model"\n{row}\n'))
