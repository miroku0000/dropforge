"""
Home Depot batch uploader: drains the Home Depot scrape queue and lists the items
on PriceYak with source="homedepot".

Mirror of batch_uploader_newegg.py -- same PriceYak create_batch endpoint and
business-policy profile ids; differences: source="homedepot", product_ids come
from each queued item's data["hd_item"] (the numeric Home Depot item id from the
/p/.../<itemId> URL), its own queue (scrape_homedepot_batch), and
set_source_tag=True so the listings carry a "homedepot" tag on PriceYak and the
experiment can be measured against the Amazon inventory.

Usage:
    python batch_uploader_homedepot.py                 # monitor the queue (run alongside the scraper)
    python batch_uploader_homedepot.py ids.txt         # upload item ids from a file, one per line
"""

import requests
import sys
import json
import time
import os
from scrape_homedepot_batch import batch_manager

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import config
account_id = config.PY_ACCOUNT_ID
api_key = config.PY_API_KEY

SOURCE = "homedepot"
QUEUE_FILE = os.path.join("..", "data", "homedepot_scrape_queue.jsonl")


def login(account_id, api_key):
    response = requests.post(
        f"https://www.priceyak.com/v0/account/{account_id}/api_login",
        headers={"Content-Type": "application/json"},
        json={"api_key": api_key},
    )
    return response.json()["token"]


def upload_batch_to_priceyak(product_ids, token, titles=None):
    from fcc_gate import ready
    from listing_prefilter import NoopResp
    product_ids = ready(product_ids, titles, retailer="homedepot")
    if not product_ids:
        return NoopResp()
    url = f"https://www.priceyak.com:443/v0/account/{account_id}/requests/create_batch"
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Origin": "https://www.priceyak.com",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-US,en;q=0.9",
        "Authorization": "Bearer " + token,
    }
    json_data = {
        "options": {
            "condition": "new",
            "disable_repricing": 0,
            "include_weight": 0,
            "list_variants": False,
            "needs_review": False,
            "payment_profile_id": "226060214021",
            "return_profile_id": "286754074021",
            "set_destination_tags": True,
            "set_source_tag": True,
            "shipping_profile_id": "280543477021",
            "slowly": False,
        },
        "product_ids": product_ids,
        "source": SOURCE,
    }
    response = requests.post(url, headers=headers, json=json_data)
    response.submitted_ids = product_ids
    return response


def _product_ids_from_items(items):
    ids = []
    for item in items:
        pid = (item.get("data") or {}).get("hd_item")
        if pid:
            ids.append(str(pid))
    return ids


def monitor_and_upload():
    print("Starting Home Depot batch uploader monitor...")
    token = login(account_id, api_key)
    print("✓ Logged into PriceYak")

    upload_count = 0
    check_interval = 30
    idle_timeout = 600
    last_upload_time = time.time()

    while True:
        try:
            items = batch_manager.get_batch_for_upload()
        except json.JSONDecodeError as e:
            print(f"Warning: JSON decode error in queue file: {e}; rotating corrupted queue")
            if os.path.exists(QUEUE_FILE):
                os.rename(QUEUE_FILE, QUEUE_FILE.replace(".jsonl", f"_corrupted_{int(time.time())}.jsonl"))
                open(QUEUE_FILE, "w").close()
            time.sleep(5)
            continue
        except Exception as e:
            print(f"Error getting batch: {e}")
            time.sleep(5)
            continue

        if items:
            product_ids = _product_ids_from_items(items)
            if product_ids:
                print(f"\n🚀 Uploading batch of {len(product_ids)} Home Depot items: {product_ids[:5]}{'...' if len(product_ids) > 5 else ''}")
                try:
                    titles = {str(x["data"]["hd_item"]): x["data"].get("title")
                              for x in items if (x.get("data") or {}).get("hd_item")}
                    response = upload_batch_to_priceyak(product_ids, token, titles)
                    if response.status_code == 200:
                        print(f"✓ Uploaded batch {upload_count + 1}: {response.text[:200]}")
                        submitted = set(getattr(response, "submitted_ids", ()))
                        accepted = [x for x in items if str(x["data"].get("hd_item")) in submitted]
                        if accepted:
                            batch_manager.mark_uploaded(accepted)
                        print(f"Submitted {len(accepted)} of {len(items)} after policy checks")
                        upload_count += 1
                        last_upload_time = time.time()
                    else:
                        print(f"✗ Upload failed with status {response.status_code}: {response.text[:300]}")
                except Exception as e:
                    print(f"✗ Upload error: {e}")
        else:
            status = batch_manager.get_status()
            idle = time.time() - last_upload_time
            if status:
                pending, scraped, uploaded = status.get("items_pending", 0), status.get("items_scraped", 0), status.get("items_uploaded", 0)
                if pending == 0 and scraped > 0:
                    print(f"\n✅ All items processed! {uploaded}/{scraped} uploaded")
                    break
                print(f"⏳ Scraped {scraped}, uploaded {uploaded}, pending {pending} (auto-exit in {(idle_timeout - idle)/60:.1f} min if idle)")
            else:
                print(f"⏳ Waiting for scraper... (auto-exit in {(idle_timeout - idle)/60:.1f} min)")
            if idle >= idle_timeout:
                print(f"\n⏱️ Idle for {idle_timeout/60:.0f} minutes; exiting.")
                break
        time.sleep(check_interval)

    print(f"\n🎉 Home Depot uploading complete: {upload_count} batch(es).")


def upload_from_file(path):
    with open(path) as f:
        ids = [l.strip() for l in f if l.strip() and not l.startswith("#")]
    if not ids:
        print("No item ids to upload"); return
    token = login(account_id, api_key)
    r = upload_batch_to_priceyak(ids, token)
    print(f"Status: {r.status_code}\n{r.text[:500]}")


def main():
    if len(sys.argv) > 1:
        upload_from_file(sys.argv[1])
    else:
        monitor_and_upload()


if __name__ == "__main__":
    main()
