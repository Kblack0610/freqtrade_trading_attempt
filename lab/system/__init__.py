"""The systematic engine: one paper book across ETFs and crypto, sized by Carver's Systematic Trading (2015).

prices -> rules -> combine -> size -> portfolio -> buffer -> execute. `instruments.toml` and `rules.toml` say which
instruments and rule variations exist, `book.toml` the book's own settings; `instruments.py`, `rules.py` and `engine.py`
are pure (no database, no network: lab/tests/test_system.py checks their imports). Only the two ends know a venue.
"""
