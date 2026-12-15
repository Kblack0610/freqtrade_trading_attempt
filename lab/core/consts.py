"""Constants more than one lab module needs, written once: a timezone, the checkout and results paths a job reads from its
environment, and the words two venues or two jobs share. Stdlib only, so any module may import it."""
import datetime as dt
import os
from pathlib import Path
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
EASTERN = ZoneInfo("America/New_York")

REPO_ENV = Path(os.environ.get("REPO", "/repo"))  # the checkout a job runs from (the image's /repo)
REPO_ROOT = Path(__file__).resolve().parents[2]  # this checkout, wherever it sits
RESULTS = Path(os.environ.get("LAB_RESULTS", "/lab"))  # the lab PVC
USER_DATA = Path(os.environ.get("FT_USER_DATA", "/repo/user_data"))
ROSTER = Path(os.environ.get("LEAGUE_ROSTER", "/etc/freqtrade-league/roster.tsv"))
API_PORT = 8080  # a freqtrade bot's REST API
SHARD = int(os.environ.get("JOB_COMPLETION_INDEX", "0"))  # this pod's index in an indexed Job
TRAIN_DAYS = int(os.environ.get("WF_TRAIN_DAYS", "180"))  # the walk-forward's train window, which calibration reads too

BASE = "base"  # the roster's word for no overlay
QUOTE = "USDT"
SOURCE = "paper"  # the fills view's source: one paper ledger
KUCOIN = "kucoin"  # the venue kucoin_listings reads and carry measures
SKIP = 99  # a job step's "nothing to do": lab/__main__.py ends the job there, the rest unrun
CCXT_ID = {"okx": "okx", "kucoin": "kucoinfutures"}  # a futures venue's ccxt exchange id
