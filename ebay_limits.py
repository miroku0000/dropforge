"""
eBay monthly selling-limit headroom via GetMyeBaySelling, authenticated with the
OAuth token (X-EBAY-API-IAF-TOKEN) that airotate already refreshes -- the legacy
Auth'n'Auth token in credentials.txt is expired.

Returns (quantity_remaining, amount_remaining) = how many more items / how much
$ value you can list THIS calendar month.
"""

import os
from datetime import datetime, timedelta

import requests
import xml.etree.ElementTree as ET

# NOTE: deliberately does NOT import ebay_utils. Its module-level @cache
# decorators (persist_cache) walk every file in the cache dirs on import --
# hundreds of thousands of entries -- which took minutes and made this probe
# time out on every run since June 2026. We only need the token string.
CREDENTIALS_FILE = "credentials.txt"


def _read_creds(path=CREDENTIALS_FILE):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Credentials file not found: {path}")
    creds = {}
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                creds[k.strip()] = v.strip()
    return creds


def _expired(creds):
    """True if token_expiry is missing/unparseable or within 5 minutes of now."""
    exp = creds.get("token_expiry", "")
    try:
        t = datetime.fromisoformat(exp.replace("Z", "")) if "T" in exp else datetime.strptime(exp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    return datetime.now() >= t - timedelta(minutes=5)


def _load_token(path=CREDENTIALS_FILE):
    """Current OAuth user token, refreshing it first if it has expired. The
    2-hour token is refreshed by airotate at 06:00, so the noon controller run
    (and anything else off-cycle) would otherwise always see a stale one."""
    creds = _read_creds(path)
    if _expired(creds):
        import ai_ebay_refresh_oauth_token
        if ai_ebay_refresh_oauth_token.refresh_token():
            creds = _read_creds(path)
    if not creds.get("token"):
        raise RuntimeError(f"no 'token=' line in {path}")
    return creds["token"]

ENDPOINT = "https://api.ebay.com/ws/api.dll"
NS = {"e": "urn:ebay:apis:eBLBaseComponents"}
_BODY = """<?xml version="1.0" encoding="utf-8"?>
<GetMyeBaySellingRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <ErrorLanguage>en_US</ErrorLanguage>
  <DetailLevel>ReturnSummary</DetailLevel>
  <SellingSummary><Include>true</Include></SellingSummary>
</GetMyeBaySellingRequest>"""


def get_limits():
    """Return (quantity_remaining:int, amount_remaining:float). Raises on failure."""
    tok = _load_token()
    headers = {
        "X-EBAY-API-COMPATIBILITY-LEVEL": "1193",
        "X-EBAY-API-CALL-NAME": "GetMyeBaySelling",
        "X-EBAY-API-SITEID": "0",
        "Content-Type": "text/xml",
        "X-EBAY-API-IAF-TOKEN": tok,
    }
    r = requests.post(ENDPOINT, headers=headers, data=_BODY, timeout=40)
    r.raise_for_status()
    summ = ET.fromstring(r.text).find(".//e:Summary", NS)
    if summ is None:
        raise RuntimeError("no <Summary> in GetMyeBaySelling response: " + r.text[:300])
    q = summ.find("e:QuantityLimitRemaining", NS)
    a = summ.find("e:AmountLimitRemaining", NS)
    return int(q.text), float(a.text)


if __name__ == "__main__":
    q, a = get_limits()
    print(f"eBay monthly headroom: {q} items, ${a:,.2f}")
