"""Constants more than one lab module needs, written once: the timezones, a job step's skip code, and the
exchange ids. Stdlib only, so any module may import it."""
import datetime as dt
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
EASTERN = ZoneInfo("America/New_York")

SKIP = 99  # a job step's "nothing to do": lab/__main__.py ends the job there, the rest unrun
CCXT_ID = {"okx": "okx", "kucoin": "kucoinfutures"}  # a futures venue's ccxt exchange id
