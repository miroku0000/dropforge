import requests
import sys

if len(sys.argv) > 1:
    file_path = sys.argv[1]
    print(file_path)
else:
    file_path = "d:\\zikprocessor\\data\\listme.txt"


import requests

import requests
import sys
import json


def txt_to_lst(file_path):
    try:
        stopword = open(file_path, "r")
        lines = stopword.read().split("\n")
        print(lines)
        lines.pop()
        return lines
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
print(file_path)
from listing_prefilter import clean
listme = clean(txt_to_lst(file_path), token=token, label="manual")
if not listme:
    print("Nothing eligible for publication")
    raise SystemExit(0)
print(str(len(listme)))
burp0_url = f"https://www.priceyak.com:443/v0/account/{config.PY_ACCOUNT_ID}/requests/create_batch"
burp0_cookies = {}

burp0_headers = {
    "Content-Type": "application/json",
    "Accept": "*/*",
    "Origin": "https://www.priceyak.com",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
    "Authorization": "Bearer " + token,
}
burp0_json = {
    "options": {
        "condition": "new",
        "disable_repricing": 0,
        "include_weight": 0,
        "list_variants": False,
        "needs_review": False,
        "payment_profile_id": "226060214021",
        "return_profile_id": "286754074021",
        "set_destination_tags": True,
        "set_source_tag": False,
        "shipping_profile_id": "280543477021",
        "slowly": False,
    },
    "product_ids": listme,
    "source": "amazon",
}
r = requests.post(
    burp0_url, headers=burp0_headers, cookies=burp0_cookies, json=burp0_json
)


print(r.status_code)
# print(r.text)
