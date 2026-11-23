"""ai_zik_competitors: ranking sellers, leaving our own store out."""
import ai_zik_competitors as c


def row(seller, item, sales="0", price="$50.00"):
    return {"seller": seller, "feedback": "10", "seller_sales_30d": sales, "title": "t",
            "sales_30d": sales, "total_sold": sales, "price": price, "item": item}


RESULTS = {
    "A1": {"rows": [row("us", "111"), row("rival", "900", "5"), row("idle", "901")]},
    "A2": {"rows": [row("us", "222"), row("rival", "902", "2")]},
    "A3": {"rows": [row("idle", "903"), row("idle", "904")]},
}


def test_own_store_is_recognised_by_its_listings():
    assert c.own_sellers(RESULTS, active_item_ids={"111", "222"}) == ["us"]
    assert c.own_sellers(RESULTS, active_item_ids={"111"}) == []      # one overlap is not enough


def test_rank_orders_by_shared_products_then_sales_and_skips_us():
    ranked = c.rank(RESULTS, ["US"])
    assert [s["seller"] for s in ranked] == ["rival", "idle"]
    assert ranked[0]["sales_on_ours"] == 7 and len(ranked[0]["products"]) == 2
    assert len(ranked[1]["products"]) == 2 and ranked[1]["sales_on_ours"] == 0


def test_query_is_shortened_and_cleaned():
    q = c.query_for("Tape King Clear Packing Tape 3 Inch Wide (24 Rolls) | Heavy Duty, Strong one two three four")
    assert "|" not in q and "(" not in q and len(q.split()) == 12
