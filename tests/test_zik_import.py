"""zik_import: parsing a scan, skipping what was already submitted, cohort log."""
import zik_import as z


def test_parse_token_file_sorts_by_sales_and_drops_non_asins(tmp_path):
    p = tmp_path / "scan.txt"
    p.write_text("# comment B0AAAAAAAA:99\nB0AAAAAAA1:3 B0AAAAAAA2:49\n8169512557:11 B0AAAAAAA1:5\n")
    assert z.parse(str(p)) == [("B0AAAAAAA2", 49), ("B0AAAAAAA1", 5)]


def test_parse_zik_csv(tmp_path):
    p = tmp_path / "ZikAnalytics.csv"
    p.write_text("Title,ASIN,Supplier price,Sales\nx,B0AAAAAAA1,29.99,7\ny,notanasin,1,1\nz,b0aaaaaaa2,30,12\n")
    assert z.parse(str(p)) == [("B0AAAAAAA2", 12), ("B0AAAAAAA1", 7)]


def test_choose_skips_already_submitted_and_caps():
    rows = [("B0AAAAAAA1", 9), ("B0AAAAAAA2", 8), ("B0AAAAAAA3", 7)]
    assert z.choose(rows, {"B0AAAAAAA2": {}}, 5) == [("B0AAAAAAA1", 9), ("B0AAAAAAA3", 7)]
    assert z.choose(rows, {}, 1) == [("B0AAAAAAA1", 9)]


def test_record_and_load_cohort_round_trip(tmp_path):
    path = str(tmp_path / "d" / "cohort.jsonl")
    z.record([("B0AAAAAAA1", 9)], "scan.txt", path=path, day="2026-11-22")
    z.record([("B0AAAAAAA2", 4)], "scan2.txt", path=path, day="2026-11-23")
    c = z.load_cohort(path)
    assert set(c) == {"B0AAAAAAA1", "B0AAAAAAA2"}
    assert c["B0AAAAAAA1"]["competitor_sales_30d"] == 9 and c["B0AAAAAAA2"]["date"] == "2026-11-23"


def test_competitor_ratios_reads_scan_rows(tmp_path):
    import json
    import zik_import
    (tmp_path / "autopilot_1_20261122.json").write_text(json.dumps(
        [{"asin": "B0AAAAAAAA", "ebay_price": "$70.00", "cost": "$35.00"},
         {"asin": "B0BBBBBBBB", "ebay_price": "$30.00", "cost": "$0"}]))
    (tmp_path / "competitors_20261122.json").write_text(json.dumps({"results": {}, "ranked": []}))
    assert zik_import.competitor_ratios(str(tmp_path)) == {"B0AAAAAAAA": 2.0}
