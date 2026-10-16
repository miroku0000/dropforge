# -*- coding: utf-8 -*-
"""
eBay OAuth re-consent helper -- mint a NEW REFRESH TOKEN.

WHY THIS EXISTS
---------------
`ai_ebay_refresh_oauth_token.py` trades a refresh token for a 2-hour access
token and is what airotate runs daily. That works until the REFRESH token
expires (18 months), at which point every eBay call in the pipeline stops and
the only way back is a browser re-consent.

The script that looked like it did that -- `ai_ebay_get_oauth_token.py` --
does NOT. It scrapes whatever token string the developer portal happens to
display and writes only `token=` with a 2-hour expiry; it never captures a
`refresh_token`. So on the day the refresh token dies, that script buys two
hours and the next run fails again.

Re-consent needs the authorization_code grant, which is what this does:

    python ai_ebay_oauth_consent.py --consent-url
        -> prints the consent URL. Open it in a browser signed in as the
           SELLER account (not just the developer account), click Agree, and
           copy the `code=` value out of the redirected URL.

    python ai_ebay_oauth_consent.py --code "v^1.1#i^1#f^0#..."
        -> exchanges the code, VALIDATES the new tokens against the live API
           BEFORE touching credentials.txt, backs the file up, then saves
           `token`, `refresh_token`, `token_expiry` and records the refresh
           token's expiry date as a comment.

    python ai_ebay_oauth_consent.py --check
        -> report the current credential state without changing anything.

GOTCHAS THIS ENCODES (all learned the hard way on 2026-10-16)
-------------------------------------------------------------
* The authorization code is SINGLE-USE and expires in ~5 minutes.
* `redirect_uri` must be the RuName, NOT a URL, and it must be byte-identical
  to the one used in the consent URL or the authorize call 400s with
  `invalid_request`. The archive/ directory contains THREE wrong RuNames
  (...-nxdvxnid, ...-uibfhrpwm, and the appid itself); the working one is
  RUNAME below. Never source a RuName from archive/.
* `refresh_token_expires_in` is returned ONLY by the authorization_code grant.
  The refresh grant omits it, which is why nothing could tell us how much life
  was left. We now write it into credentials.txt as a comment.
* The scope list must match `ai_ebay_refresh_oauth_token.SCOPES` or later
  refreshes start failing on missing scopes -- so it is IMPORTED from there
  rather than duplicated.
* Trading API's `HardExpirationWarning` tracks the ACCESS token and rolls
  forward on every refresh. It is not a re-consent deadline; don't panic on it.
"""
import argparse
import base64
import datetime
import json
import os
import shutil
import sys
import urllib.parse

import requests

AUTHORIZE_URL = "https://auth.ebay.com/oauth2/authorize"
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
TRADING_URL = "https://api.ebay.com/ws/api.dll"
CREDENTIALS_FILE = "credentials.txt"

# Verified working 2026-10-16 (the code exchange succeeded first try with it).
RUNAME = "Randy_Flood-RandyFlo-AIItem-hwlnyk"


def load_credentials(path=CREDENTIALS_FILE):
    creds = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                creds[k.strip()] = v.strip()
    return creds


def scopes():
    """Import the scope list from the refresh script so the two cannot drift."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_rt", "ai_ebay_refresh_oauth_token.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.SCOPES


def basic_auth(creds):
    raw = "%s:%s" % (creds["appid"], creds["certid"])
    return base64.b64encode(raw.encode()).decode()


def consent_url(creds, runame=RUNAME):
    return "%s?%s" % (AUTHORIZE_URL, urllib.parse.urlencode({
        "client_id": creds["appid"],
        "response_type": "code",
        "redirect_uri": runame,
        "scope": scopes(),
    }, quote_via=urllib.parse.quote))


def exchange(creds, code, runame=RUNAME):
    """authorization_code -> {access_token, refresh_token, refresh_token_expires_in}."""
    r = requests.post(TOKEN_URL, timeout=40,
                      headers={"Content-Type": "application/x-www-form-urlencoded",
                               "Authorization": "Basic " + basic_auth(creds)},
                      data={"grant_type": "authorization_code",
                            "code": code, "redirect_uri": runame})
    return r.status_code, r.json()


def validate(creds, tokens):
    """Prove the new tokens work BEFORE overwriting a credential that currently
    does. Returns (ok, list_of_check_results)."""
    import re
    out = []
    auth = {"Content-Type": "application/x-www-form-urlencoded",
            "Authorization": "Basic " + basic_auth(creds)}

    r = requests.post(TOKEN_URL, headers=auth, timeout=40,
                      data={"grant_type": "refresh_token",
                            "refresh_token": tokens["refresh_token"]})
    out.append(("new refresh token mints an access token", r.status_code == 200, r.status_code))

    r2 = requests.post(TOKEN_URL, headers=auth, timeout=40,
                       data={"grant_type": "refresh_token",
                             "refresh_token": tokens["refresh_token"], "scope": scopes()})
    out.append(("all requested scopes are granted", r2.status_code == 200, r2.status_code))

    hx = {"X-EBAY-API-COMPATIBILITY-LEVEL": "967", "X-EBAY-API-CALL-NAME": "GeteBayOfficialTime",
          "X-EBAY-API-SITEID": "0", "Content-Type": "text/xml",
          "X-EBAY-API-APP-NAME": creds["appid"], "X-EBAY-API-DEV-NAME": creds["devid"],
          "X-EBAY-API-CERT-NAME": creds["certid"]}
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<GeteBayOfficialTimeRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            '<RequesterCredentials><eBayAuthToken>%s</eBayAuthToken></RequesterCredentials>'
            '</GeteBayOfficialTimeRequest>') % tokens["access_token"]
    t = requests.post(TRADING_URL, data=body.encode(), headers=hx, timeout=60).text
    ack = (re.search(r"<Ack>(.*?)</Ack>", t) or [None, "?"])[1]
    out.append(("new access token works on Trading API", ack == "Success", ack))

    return all(ok for _, ok, _ in out), out


def save(tokens, path=CREDENTIALS_FILE):
    """Back up, then update token / refresh_token / token_expiry in place."""
    backup = "%s.bak-%s" % (path, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copyfile(path, backup)

    now = datetime.datetime.now()
    access_exp = now + datetime.timedelta(seconds=int(tokens["expires_in"]))
    refresh_exp = now + datetime.timedelta(seconds=int(tokens["refresh_token_expires_in"]))

    lines = open(path, "r", encoding="utf-8", errors="replace").read().splitlines(keepends=True)
    seen, out = set(), []
    for ln in lines:
        if ln.startswith("token="):
            out.append("token=%s\n" % tokens["access_token"]); seen.add("token")
        elif ln.startswith("refresh_token="):
            out.append("refresh_token=%s\n" % tokens["refresh_token"]); seen.add("refresh_token")
        elif ln.startswith("token_expiry="):
            out.append("token_expiry=%s\n" % access_exp.isoformat()); seen.add("token_expiry")
        elif ln.startswith("# Token expires at:") or ln.startswith("# Refresh token expires at:"):
            continue
        else:
            out.append(ln)
    for key, line in (("token", "token=%s\n" % tokens["access_token"]),
                      ("refresh_token", "refresh_token=%s\n" % tokens["refresh_token"]),
                      ("token_expiry", "token_expiry=%s\n" % access_exp.isoformat())):
        if key not in seen:
            out.append(line)
    out.append("# Token expires at: %s\n" % access_exp.strftime("%Y-%m-%d %H:%M:%S"))
    out.append("# Refresh token expires at: %s (18 months, re-consented %s)\n"
               % (refresh_exp.strftime("%Y-%m-%d %H:%M:%S"), now.strftime("%Y-%m-%d")))
    open(path, "w", encoding="utf-8", newline="").write("".join(out))
    return backup, access_exp, refresh_exp


def check(creds):
    print("appid        : %s" % creds.get("appid"))
    print("RuName       : %s" % RUNAME)
    print("refresh_token: %s" % ("present (len %d)" % len(creds["refresh_token"])
                                 if creds.get("refresh_token") else "MISSING"))
    print("token_expiry : %s" % creds.get("token_expiry", "-"))
    for ln in open(CREDENTIALS_FILE, "r", encoding="utf-8", errors="replace"):
        if ln.startswith("# Refresh token expires at:"):
            print(ln.rstrip())
    if creds.get("refresh_token"):
        r = requests.post(TOKEN_URL, timeout=40,
                          headers={"Content-Type": "application/x-www-form-urlencoded",
                                   "Authorization": "Basic " + basic_auth(creds)},
                          data={"grant_type": "refresh_token",
                                "refresh_token": creds["refresh_token"]})
        print("refresh grant: HTTP %s%s" % (r.status_code,
              "  <-- re-consent needed" if r.status_code != 200 else "  (healthy)"))


def main():
    ap = argparse.ArgumentParser(description="eBay OAuth re-consent (mint a new refresh token)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--consent-url", action="store_true", help="Print the consent URL and exit")
    g.add_argument("--code", help="Authorization code from the redirect (single-use, ~5 min)")
    g.add_argument("--check", action="store_true", help="Report credential state, change nothing")
    ap.add_argument("--runame", default=RUNAME, help="Override the RuName (must match the consent URL)")
    args = ap.parse_args()

    if not os.path.exists(CREDENTIALS_FILE):
        sys.exit("%s not found -- run from D:\\zikprocessor\\src" % CREDENTIALS_FILE)
    creds = load_credentials()

    if args.check:
        check(creds)
        return 0

    if args.consent_url:
        print("Open this in a browser signed in as the SELLER account, click Agree,")
        print("then copy the code= value from the redirected URL:\n")
        print(consent_url(creds, args.runame))
        print("\nThen: python ai_ebay_oauth_consent.py --code \"<code>\"")
        return 0

    code = args.code.strip()
    if code.startswith("http"):            # they pasted the whole redirect URL
        q = urllib.parse.parse_qs(urllib.parse.urlparse(code).query)
        code = (q.get("code") or [""])[0]
        print("extracted code from pasted URL")
    if not code:
        sys.exit("no authorization code found")

    status, tokens = exchange(creds, code, args.runame)
    print("exchange -> HTTP %s" % status)
    if status != 200:
        print(json.dumps(tokens, indent=1)[:400])
        sys.exit("exchange failed -- credentials.txt untouched. Codes are single-use and "
                 "expire in ~5 min; re-run --consent-url for a fresh one.")
    for k, v in tokens.items():
        print("  %-26s %s" % (k, "<len %d>" % len(str(v)) if "token" in k else v))

    ok, results = validate(creds, tokens)
    print("\nvalidating BEFORE writing:")
    for label, good, detail in results:
        print("  [%s] %-42s (%s)" % ("OK" if good else "FAIL", label, detail))
    if not ok:
        sys.exit("validation failed -- credentials.txt untouched")

    backup, access_exp, refresh_exp = save(tokens)
    print("\nsaved. backup: %s" % backup)
    print("access token expires : %s" % access_exp.strftime("%Y-%m-%d %H:%M:%S"))
    print("REFRESH token expires: %s  (%.0f days)"
          % (refresh_exp.strftime("%Y-%m-%d"), int(tokens["refresh_token_expires_in"]) / 86400))
    return 0


if __name__ == "__main__":
    sys.exit(main())
