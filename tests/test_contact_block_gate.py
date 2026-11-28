"""Manufacturer contact blocks and international phone/fax in the policy gate.

WHY: listing 227636837547 (3-Piece Turkish Cotton Towel Set, ASIN B0FH13LW5S)
was hidden 2026-11-28 under "Offering to Buy or Sell Outside of eBay" -- the
second such hide in two days. Its Amazon source page carries a full manufacturer
contact block, which PriceYak copies verbatim into the eBay description:

    Manufacturer Contact Information ELLA IC VE DIS TICARET LTD. STI.,
    HACIYUPLU MAH. 3123 SOK. NO:13, MERKEZEFENDI, DENIZLI, TURKIYE,
    PAMUKKALE V.D. 332 040 2556, Tel. (90) 258 3717136, Fax. (90) 258 3717137

The toll-free work (dcb0e24) only reached HIGH here by luck: the Turkish tax
number happened to match the US 3-3-4 PHONE shape, while "Tel. (90) 258 3717136"
scanned completely clean and the phrase sat 120 chars from the first number --
outside the old 40-char window.
"""
import pytest

import policy_content_filter as F


HARBOUR_BLOCK = (
    "Manufacturer HarbourLoom Manufacturer Contact Information "
    "ELLA IC VE DIS TICARET LTD. STI., HACIYUPLU MAH. 3123 SOK. NO:13, "
    "MERKEZEFENDI, DENIZLI, TURKIYE, PAMUKKALE V.D. 332 040 2556, "
    "Tel. (90) 258 3717136, Fax. (90) 258 3717137"
)


# -------------------------------------------------------------- HARBOUR catch
def test_harbour_block_is_high():
    r = F.scan(HARBOUR_BLOCK)
    assert r["high"], r


@pytest.mark.parametrize("fragment", [
    "Tel. (90) 258 3717136",        # was invisible before this change
    "Fax. (90) 258 3717137",
    "332 040 2556",                 # the tax number
    "Manufacturer Contact Information",
])
def test_every_element_of_the_harbour_block_is_caught(fragment):
    assert fragment in F.scan(HARBOUR_BLOCK)["high"], F.scan(HARBOUR_BLOCK)


def test_the_phrase_now_reaches_high_despite_the_distance():
    """The first number is ~120 chars away -- beyond the old 40-char window."""
    assert F.CONTACT_NUMBER_WINDOW >= 150
    assert "Manufacturer Contact Information" in F.scan(HARBOUR_BLOCK)["high"]


def test_harbour_block_strips_clean_and_is_revisable():
    desc = "<p>Luxury Bathroom Towels, soft and absorbent. " + HARBOUR_BLOCK + "</p>"
    new, removed = F.strip_violations(desc)
    assert removed
    assert "3717136" not in new and "332 040 2556" not in new
    assert "Contact Information" not in new
    assert "Luxury Bathroom Towels" in new      # product copy survives
    assert F.scan(new)["high"] == []            # clean -> revise, not quarantine


# ------------------------------------------------------------ CanDo regression
def test_cando_toll_free_still_caught():
    """dcb0e24 must not regress."""
    r = F.scan("Manufacturer Contact Information 18004312830")
    assert "18004312830" in r["high"]


@pytest.mark.parametrize("number", [
    "18004312830", "1-800-431-2830", "(800) 431-2830", "8004312830",
    "1.888.555.1234", "1-866-555-0100",
])
def test_toll_free_variants_still_caught(number):
    assert F.scan("Contact Information %s" % number)["high"]


# ------------------------------------------------- international / labelled
@pytest.mark.parametrize("text", [
    "Tel. (90) 258 3717136",
    "Fax. +90 258 3717137",
    "+90 258 3717136",
    "Telephone: +44 20 7946 0958",
    "Phone no. +86 755 1234 5678",
    "WhatsApp +1 415 555 0132",
    "Mobile: 07700 900123",
    "hotline 0800 123 4567",
    "Fax: (90) 258 3717137",
])
def test_international_and_labelled_numbers_are_high(text):
    assert F.scan(text)["high"], text


@pytest.mark.parametrize("text", [
    "tax no. 332 040 2556",
    "VAT No. 123456789",
    "Tax Number 9988776655",
    "company reg 04567890",
])
def test_tax_and_registration_ids_are_high(text):
    assert F.scan(text)["high"], text


# -------------------------------------------------------- false-positive guards
@pytest.mark.parametrize("text", [
    "Item model number: 10-0758",
    "UPC: 018004312830",
    "EAN: 6976756941123",
    "MPN: 600-100-1044-UG",
    "Part 8004312830X variant",
    "Battery capacity 1800mAh rechargeable",
    "Capacity: 18000mAh power bank",
    "Dimensions 0.75 x 2.75 x 3.5 inches",
    "Package Dimensions 12.4 x 8.7 x 3.1 inches; 1.2 Pounds",
    "Model 8884312830123456 serial",
    "Telephone Type: Corded",          # the label without a number
    "Intel Core i7 processor",         # 'tel' inside a word
    "VAT included in price",           # the label without digits
    "Voltage +12 V DC 2.5 A",          # a '+' that is not a country code
    "Weight 18004 grams approx",
    "Brand: PEDOBALI | Model: AFG156 | Part Number: AFG156",
])
def test_specs_and_identifiers_are_not_flagged(text):
    """A false positive here strips a real specifics line off a live listing."""
    assert F.scan(text)["high"] == [], F.scan(text)


# ------------------------------------------- real catalogue text as controls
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
def test_real_listing_text_stays_clean(iid, text):
    assert F.scan(text)["high"] == [], "false positive on %s: %s" % (iid, F.scan(text))


# ------------------------------------------------------------------ specifics
def test_contact_block_in_item_specifics_is_high():
    sev, detail = F.classify("Clean Title", "<p>clean</p>",
                             {"Manufacturer Contact Information": [HARBOUR_BLOCK]})
    assert sev == "HIGH"
    assert detail["high"]


# -------------------------------------------- beacon: must NOT be quarantined
BEACON_IMG = ('<img src="https://eb.fixelpixel.net/pte/ebay-227523990064.png" '
              'width="1" height="1" style="display:none">')
FONTS_LINK = ('<link rel="stylesheet" '
              'href="https://fonts.googleapis.com/css?family=Open+Sans:300,600">')


def test_sanitize_strips_the_fonts_link_but_not_the_beacon_img():
    """Verified against the real markup 2026-11-28. strip_external_refs refuses
    to delete an external src on a CONTENT element, so the beacon survives as
    residual -- which is why it must not drive a quarantine."""
    desc = "<html>" + FONTS_LINK + "<body><p>Copy.</p>" + BEACON_IMG + "</body></html>"
    clean, removed, residual = F.sanitize_for_listing(desc)
    assert "googleapis" not in clean            # link element deleted
    assert "fixelpixel" in clean                # beacon img survives
    assert any("googleapis" in r for r in removed)
    assert residual and any(h == "eb.fixelpixel.net" for _k, h, _s in residual)


def test_beacon_only_residual_is_recognised_as_infra():
    _clean, _removed, residual = F.sanitize_for_listing("<p>Copy.</p>" + BEACON_IMG)
    assert F.residual_is_infra_only(residual) is True


def test_a_real_third_party_residual_is_not_infra_only():
    """A genuine off-eBay image must still quarantine."""
    bad = '<img src="https://evil-shop.example.com/promo.png">'
    _clean, _removed, residual = F.sanitize_for_listing("<p>Copy.</p>" + bad)
    assert residual
    assert F.residual_is_infra_only(residual) is False


def test_mixed_residual_is_not_infra_only():
    desc = "<p>Copy.</p>" + BEACON_IMG + '<img src="https://evil-shop.example.com/p.png">'
    _clean, _removed, residual = F.sanitize_for_listing(desc)
    assert F.residual_is_infra_only(residual) is False


def test_empty_residual_is_not_infra_only():
    assert F.residual_is_infra_only([]) is False
