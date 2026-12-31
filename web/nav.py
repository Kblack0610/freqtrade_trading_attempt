"""The site's tabs, as data: group headings, titles, paths and the paths each tab also marks as current.

One question per tab. base.html loops over `groups(path)`; the shell markup is web-kit's (web/kit.lock).
"""

# (group, [(title, path, extra prefixes the tab also owns)])
TABS = (
    ("System", (
        ("System", "/", ()),
        ("Instruments", "/instruments", ()),
        ("Rules", "/rules", ()),
    )),
    ("Now", (
        ("Today", "/today", ()),
        ("History", "/history", ()),
        ("Desk", "/desk", ()),
        ("Overview", "/overview", ("/bots", "/trades")),
        ("Live", "/live", ()),
        ("Leagues", "/leagues", ()),
        ("Book", "/book", ()),
        ("Accounts", "/accounts", ()),
    )),
    ("Evidence", (
        ("Strategies", "/strategies", ()),
        ("Walk-forward", "/walkforward", ()),
        ("Backtested returns", "/calendar", ()),
        ("Confidence", "/confidence", ()),
        ("Calls", "/calls", ()),
        ("Avenues", "/avenues", ()),
    )),
    ("Pipeline", (
        ("Markets", "/markets", ("/links",)),
        ("Data", "/data", ()),
        ("Runs", "/runs", ()),
        ("Guide", "/guide", ()),
    )),
)


def current(path: str, tab_path: str, extra: tuple = ()) -> bool:
    if tab_path == "/":
        return path == "/"
    return any(path == p or path.startswith(p + "/") for p in (tab_path, *extra))


def groups(path: str) -> list[dict]:
    return [{"name": name, "tabs": [{"title": t, "path": p, "current": current(path, p, extra)} for t, p, extra in tabs]}
            for name, tabs in TABS]
