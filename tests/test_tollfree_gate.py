"""Toll-free / contact-information detection in the off-eBay policy gate.

WHY: listing 227636561409 (CanDo Digi-Flex, ASIN B00NBEZWZ0) was hidden by eBay
on 2026-11-28 under "Offering to Buy or Sell Outside of eBay". Its only trigger
was the description's closing line --

    Manufacturer Contact Information 18004312830

-- eleven digits, no separators. The pre-existing PHONE pattern requires a
separator between every group, so scan() returned high: [] and the gate passed
it. These tests pin both directions: the trigger must be caught, and real
catalogue text must not be.
"""
import pytest

import policy_content_filter as F


# ------------------------------------------------------------------ must catch
def test_the_exact_cando_trigger_is_high():
    """The literal string that got a listing hidden."""
    r = F.scan("Manufacturer Contact Information 18004312830")
    assert "18004312830" in r["high"]
    assert any("Contact Information" in h for h in r["high"])


@pytest.mark.parametrize("text,number", [
    ("Manufacturer Contact Information 18004312830", "18004312830"),
    ("Manufacturer Contact Information 1-800-431-2830", "1-800-431-2830"),
    ("Call us at (800) 431-2830 for support", "(800) 431-2830"),
    ("Contact Information: 8004312830", "8004312830"),
    ("questions? 1.888.555.1234", "1.888.555.1234"),
    ("toll free 1 877 555 0199", "1 877 555 0199"),
    ("support line 1-866-555-0100", "1-866-555-0100"),
    ("dial 18555550123 anytime", "18555550123"),
    ("reach 1 (844) 555-0144", "1 (844) 555-0144"),
    ("helpline 8335550177", "8335550177"),
])
def test_toll_free_variants_are_caught(text, number):
    assert number in F.scan(text)["high"], F.scan(text)


def test_every_toll_free_exchange_is_covered():
    for ex in ("800", "833", "844", "855", "866", "877", "888"):
        s = "1%s5550123" % ex
        assert F.scan("Contact Information %s" % s)["high"], ex


def test_is_violation_true_for_the_trigger():
    assert F.is_violation("Manufacturer Contact Information 18004312830") is True


# -------------------------------------------------- must NOT flag (synthetic)
@pytest.mark.parametrize("text", [
    "Item model number: 10-0758",
    "UPC: 018004312830",                 # toll-free digits inside a longer UPC
    "EAN: 6976756941123",
    "MPN: 600-100-1044-UG",
    "Part 8004312830X variant",          # trailing token char
    "Battery capacity 1800mAh rechargeable",
    "Capacity: 18000mAh power bank",
    "Dimensions 0.75 x 2.75 x 3.5 inches",
    "Weight 18004 grams approx",
    "Model 8884312830123456 serial",     # digits run longer than a phone
])
def test_numeric_lookalikes_are_not_flagged(text):
    """A false positive here strips a real specifics line off a live listing."""
    assert F.scan(text)["high"] == [], F.scan(text)


def test_contact_phrase_without_a_number_is_low_not_high():
    """Amazon uses 'Contact Information' as a bare spec label."""
    r = F.scan("Contact Information available in the printed manual")
    assert r["high"] == []
    assert any("Contact Information" in l for l in r["low"])


# ------------------------------------------------- must NOT flag (real text)
# Verbatim excerpts from live listings pulled 2026-11-28. The new patterns must
# stay silent on real catalogue copy; pre-existing INFRA/LOW verdicts are fine.
REAL_CONTROLS = [
    ("227536466353", "smallbatch Freeze Dried Raw Dog Food, Grass-Fed Beef Recipe, 25 oz "
                     "Discover the ultimate in canine nutrition with smallbatch Freeze Dried "
                     "Raw Dog Food , a premium choice for pet owners who prioritize quality"),
    ("227624723000", "210 Pcs 0.25 oz White Glue Sticks Bulk for Classroom Crafts Brand: "
                     "PEDOBALI | Model: AFG156 | Part Number: AFG156 Product Overview: "
                     "Introducing the PEDOBALI White Glue Sticks Bulk Pack, a versatile and"),
    ("227594136156", "Discover the Ultimate in Body Care with Necessaire's Body Lotion "
                     "Discovery Collection Introducing the Necessaire Body Lotion Discovery "
                     "Collection, a curated selection of daily body lotions designed to"),
    ("227568992615", "PUSKUL Natural 100% Turkish Cotton Waffle Bath Towels Set of 2, "
                     "Extra-Large Product Details Color: Natural Raw-undyed Size: Bath Towels "
                     "- Pack of 2 Brand: puskul MPN: WAFFLETOWEL-33"),
    ("227601458482", "Stella & Chewy's Cage-Free Chicken Shredrs - Premium Dog Food Pouches "
                     "- Perfect For Picky Eaters - 24 Pack, 2.8oz Each Product Details "
                     "Flavor Name: Chicken Size: 1 Count (Pack of 24) Brand: Stella & Chewy's"),
]


@pytest.mark.parametrize("iid,text", REAL_CONTROLS, ids=[c[0] for c in REAL_CONTROLS])
def test_real_listing_text_is_not_flagged_by_the_new_patterns(iid, text):
    assert F.TOLL_FREE.search(text) is None, "toll-free false positive on %s" % iid
    assert F.CONTACT_INFO_PHRASE.search(text) is None, "contact-phrase false positive on %s" % iid


# ----------------------------------------------------------------- stripping
def test_strip_removes_the_trigger_sentence_and_leaves_the_rest():
    desc = ("<p>Develops isolated finger strength and coordination. "
            "Also builds hand and forearm strength. "
            "Manufacturer Contact Information 18004312830</p>")
    new, removed = F.strip_violations(desc)
    assert "18004312830" not in new
    assert "Contact Information" not in new
    assert "forearm strength" in new          # legitimate copy survives
    assert "<p>" in new and "</p>" in new     # markup intact
    assert removed and any("18004312830" in r for r in removed)
    assert F.scan(new)["high"] == []          # clean on re-scan -> revisable


def test_strip_leaves_a_clean_description_untouched():
    desc = "<p>Brand: PEDOBALI | Model: AFG156 | Part Number: AFG156</p>"
    new, removed = F.strip_violations(desc)
    assert removed == []
    assert "AFG156" in new


# ----------------------------------------------------------------- specifics
def test_specifics_are_scanned_for_the_trigger():
    sev, detail = F.classify("Clean Title", "<p>clean body</p>",
                             {"Manufacturer Contact Information": ["18004312830"]})
    assert sev == "HIGH"
    assert "18004312830" in detail["high"]


def test_clean_specifics_do_not_raise_severity():
    sev, _ = F.classify("Clean Title", "<p>clean body</p>",
                        {"Brand": ["PEDOBALI"], "MPN": ["600-100-1044-UG"], "UPC": ["018004312830"]})
    assert sev == "CLEAN"


def test_classify_still_works_without_the_specifics_argument():
    """Back-compat: the gate's existing two-arg calls must keep working."""
    sev, _ = F.classify("Clean Title", "<p>clean body</p>")
    assert sev == "CLEAN"
