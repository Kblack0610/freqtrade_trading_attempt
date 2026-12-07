"""docs/systematic-trading.md must keep at least one rule row under every chapter and appendix of the book."""
import re
from pathlib import Path

LEDGER = Path(__file__).resolve().parents[2] / "docs" / "systematic-trading.md"

SECTIONS = ["Introduction"] + [f"Chapter {n}," for n in (
    "1 2 3 4 5 6 7 8 9 10 11 12 13 14 15".split())] + [
    "Epilogue", "Glossary", "Appendix A,", "Appendix B,", "Appendix C,", "Appendix D,"]


def rows_by_heading(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    head = None
    for line in text.splitlines():
        if line.startswith("## "):
            head = line[3:]
            counts[head] = 0
        elif head and re.match(r"\| (Ch\d+|Intro|Epilogue|Glossary|App [A-D])", line):
            counts[head] += 1
    return counts


def covered(counts: dict[str, int]) -> list[str]:
    return [s for s in SECTIONS if not any(h.startswith(s) and n > 0 for h, n in counts.items())]


def test_every_chapter_and_appendix_has_a_rule_row():
    assert covered(rows_by_heading(LEDGER.read_text())) == []


def test_a_chapter_with_its_rows_deleted_fails():
    text = LEDGER.read_text()
    start = text.index("## Chapter 12,")
    end = text.index("## Chapter 13,")
    assert covered(rows_by_heading(text[:start] + text[end:])) == ["Chapter 12,"]
