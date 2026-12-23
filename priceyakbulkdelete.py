import requests
import sys
import json


def txt_to_lst(file_path):
    try:
        stopword = open(file_path, "r")
        lines = stopword.read().split("\n")
        print(lines)
        lines.pop()
        out = []
        for line in lines:
            if "22" in line:
                out.append(line)
        return out

    except Exception as e:
        print(e)


import config
account_id = config.PY_ACCOUNT_ID
api_key = config.PY_API_KEY
import requests


def login(account_id, api_key):
    headers = {
        # Already added when you pass json=
        # 'Content-Type': 'application/json',
    }
    json_data = {
        "api_key": api_key,
    }
    response = requests.post(
        "https://www.priceyak.com/v0/account/{id}/api_login".format(id=account_id),
        headers=headers,
        json=json_data,
    )
    return response.json()["token"]


def get_settings(account_id, token):
    headers = {
        "Content-Type": "application/json",
        "Authorization": token,
    }

    response = requests.get(
        "https://www.priceyak.com/v0/account/{id}".format(id=account_id),
        headers=headers,
    )
    return response.text


token = login(account_id, api_key)

# NEVER print the token: it is a JWT bearer and the airotate console output is
# teed to logs/airotate_*.log, which leaked it on 2026-12-21 and 2026-12-22.
print("PriceYak token acquired (redacted, %d chars)" % len(token))
killme = txt_to_lst("d:\\zikprocessor\\data\\kill.txt")

print(killme)
if len(killme) < 1:
    print("Nothing to kill")
    exit(0)

burp0_url = f"https://www.priceyak.com:443/v0/account/{config.PY_ACCOUNT_ID}/listings/bulk_delist"
burp0_cookies = {}
burp0_headers = {
    "Content-Type": "application/json",
    "Accept": "*/*",
    "Origin": "https://www.priceyak.com",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
    "Authorization": "Bearer " + token,
}

# burp0_jsonorig={"itemids": ["225370738815", "225370738815"], "shred": False}
# burp0_json={"itemids": ["225357195239"] , "shred": False}
burp0_json = {"itemids": killme, "shred": False}
r = requests.post(
    burp0_url, headers=burp0_headers, cookies=burp0_cookies, json=burp0_json
)
print(r.text)
print(r.status_code)
