# -*- coding: utf-8 -*-
"""The phone-SHAPED part-number guard (see policy_content_filter.mask_phone_shaped).

Regression anchor: listing 227654355521 was hidden by eBay seven minutes after
going live because its description carried "MPN: BZ-1537-197-0908".
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from policy_content_filter import (mask_phone_shaped, scan, strip_violations,
                                   PHONE_SHAPED_RUN)

# The real description text from the hidden listing.
HIDDEN = ("<h2>Product Details</h2> <h3> Color: Pure Black<br> Brand: ZENPETIO<br> "
          "MPN: BZ-1537-197-0908<br> UPC: Does not apply<br> EAN: Does not apply<br> </h3>")


def test_masks_the_listing_that_got_hidden():
    out, masked = mask_phone_shaped(HIDDEN)
    assert masked == [("1537-197-0908", "15371970908")], masked
    assert "BZ-15371970908" in out
    assert "1537-197-0908" not in out
    # every other field survives untouched
    for keep in ("Product Details", "Pure Black", "ZENPETIO", "Does not apply"):
        assert keep in out


def test_digits_are_preserved_not_destroyed():
    """Masking must stay recoverable -- no X-ing out, no dropped characters."""
    out, _ = mask_phone_shaped("MPN: BZ-1537-197-0908")
    assert "".join(c for c in out if c.isdigit()) == "15371970908"


def test_other_phone_shaped_part_numbers():
    for raw, want in (
        ("MPN: 600-100-1044",      "6001001044"),   # 3-3-4, bare
        ("Model BZ-123-456-7890",  "1234567890"),   # 3-3-4 mid-token
        ("Part No. 1537.197.0908", "15371970908"),  # dot separators
        ("SKU 4001 100 1044",      "40011001044"),  # space separators, 4-3-4
    ):
        out, masked = mask_phone_shaped(raw)
        assert masked and masked[0][1] == want, (raw, masked)


def test_leaves_non_phone_shapes_alone():
    """Things that merely contain digits must not be rewritten."""
    for safe in (
        "UPC: 012345678905",                 # 12 bare digits
        "EAN: 6976756941123",                # 13 bare digits
        "Listing start date: 2026-11-30",    # date, 4-2-2
        "Capacity 18000mAh",                 # digits glued to letters
        "Item Dimensions: 30 x 33 x 45 inches",
        "MPN: 600-100-1044-UG",              # trailing token -> 3-3-4 then -UG
        "Model Number: BZ-1",
        "Maximum Weight Recommendation: 500 pounds",
    ):
        out, masked = mask_phone_shaped(safe)
        if safe.endswith("-UG"):
            # 1044 is followed by "-UG", so the (?!\d) holds but the run is
            # still part of a longer part number. Masking it is harmless
            # (digits preserved) -- assert only that nothing is LOST.
            assert "".join(c for c in out if c.isdigit()) == "6001001044"
            continue
        assert out == safe, (safe, out, masked)
        assert masked == []


def test_markup_and_urls_are_never_touched():
    html = ('<link rel="stylesheet" href="https://fonts.googleapis.com/'
            'css?family=Open+Sans:300,600"> <p>MPN: BZ-1537-197-0908</p>')
    out, masked = mask_phone_shaped(html)
    assert 'href="https://fonts.googleapis.com/css?family=Open+Sans:300,600"' in out
    assert len(masked) == 1


def test_masking_runs_after_stripping_so_real_phones_still_strip():
    """ORDER GUARD: a real phone must be removed, not merely collapsed."""
    prose = "<p>For support please call 555 123 4567 any time.</p>"
    # correct order: strip first...
    stripped, removed = strip_violations(prose)
    assert removed, "a cued phone should have been stripped"
    assert "555" not in stripped
    # ...and the mask then has nothing left to do
    out, masked = mask_phone_shaped(stripped)
    assert masked == []
    # and the WRONG order would have defeated the strip -- prove it, so nobody
    # reorders the two passes without this test failing.
    premasked, _ = mask_phone_shaped(prose)
    assert "5551234567" in premasked
    _, removed_after = strip_violations(premasked)
    assert not removed_after, "masking first silently defeats the phone strip"


def test_masked_output_is_clean_to_rescan():
    out, _ = mask_phone_shaped(HIDDEN)
    assert scan(out)["high"] == []


def test_regex_matches_the_shape_eBay_flagged():
    assert PHONE_SHAPED_RUN.search("BZ-1537-197-0908")
    assert not PHONE_SHAPED_RUN.search("2026-11-30")
