"""ai_zik_autopilot_scan: which Zik rows are worth listing."""
import ai_zik_autopilot_scan as s

GOOD = {"asin": "B0AAAAAAA1", "ebay_title": "Acme Cordless Drill 20V Kit", "flags": 0,
        "amazon_title": "Acme 20V Cordless Drill Kit with Battery", "ebay_price": "$59.99",
        "cost": "$34.00", "sales": "12"}


def test_good_row_is_kept():
    assert s.keep(GOOD) is None


def test_drop_reasons():
    assert s.keep(dict(GOOD, flags=2)) == "zik flag"
    assert s.keep(dict(GOOD, cost="$12.00", ebay_price="$30")).startswith("cost under")
    assert s.keep(dict(GOOD, ebay_price="$40.00")) == "price ratio"        # 1.18x: cannot compete
    assert s.keep(dict(GOOD, ebay_price="$149.99")) == "price ratio"       # 4.4x: wrong match
    assert s.keep(dict(GOOD, asin="8169512557")) == "not an ASIN"
    assert s.keep(dict(GOOD, amazon_title="LED Light Strip for Shelf Display")) == "title mismatch"


def test_select_dedupes_and_sorts_by_sales():
    rows = [GOOD, dict(GOOD, sales="20"), dict(GOOD, asin="B0AAAAAAA2", sales="15"), dict(GOOD, flags=1)]
    kept, why = s.select(rows)
    assert list(kept.items()) == [("B0AAAAAAA1", 20), ("B0AAAAAAA2", 15)]
    assert why == {"zik flag": 1}


def test_saved_file_is_readable_by_zik_import(tmp_path):
    import zik_import
    kept = {"B0AAAAAAA1": 20, "B0AAAAAAA2": 15}
    path = s.save("123", "t", [GOOD], kept, {"zik flag": 1}, out_dir=str(tmp_path), day="20261122")
    assert zik_import.parse(path) == [("B0AAAAAAA1", 20), ("B0AAAAAAA2", 15)]
