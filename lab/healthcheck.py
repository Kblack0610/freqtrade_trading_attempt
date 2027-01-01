"""Docker HEALTHCHECK for the trader image: exit 0 when the site (web/app.py) answers /healthz on 8000."""

import sys
import urllib.request

URL = "http://127.0.0.1:8000/healthz"


def healthy(url=URL, timeout=3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if healthy() else 1)
