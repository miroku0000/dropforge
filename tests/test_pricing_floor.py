"""The never-lose price floor: the arithmetic every automatic price change is clamped to."""
import pytest

import pricing_floor as pf


def test_floor_is_ad_rate_plus_target():
    assert pf.floor_margin_pct(0.08) == pytest.approx(0.17)
    assert pf.floor_margin_pct(0.117) == pytest.approx(0.207)


def test_default_floor_uses_the_constant_both_callers_rely_on():
    # ai_priceyak_pricing_rules and priceyak_margin_guard call it with no argument.
    assert pf.floor_margin_pct() == pytest.approx(
        max(pf.DEFAULT_AD_RATE + pf.TARGET_MARGIN_PCT, pf.ABSOLUTE_MIN_MARGIN_PCT))


def test_floor_never_drops_under_the_absolute_minimum():
    # A stale or empty ads report reading 0% must not unlock a money-losing floor.
    assert pf.floor_margin_pct(0.0) == pytest.approx(pf.ABSOLUTE_MIN_MARGIN_PCT)
    assert pf.floor_margin_pct(0.02) == pytest.approx(pf.ABSOLUTE_MIN_MARGIN_PCT)


def test_breakeven_price_nets_zero():
    price = pf.breakeven_price(50.0, ad_rate=0.08)
    assert price == pytest.approx(50.0 / (1 - 0.13 - 0.08))
    assert pf.net_at(price, 50.0, ad_rate=0.08) == pytest.approx(0.0, abs=1e-9)


def test_floor_price_keeps_the_target_margin():
    price = pf.floor_price(50.0, ad_rate=0.08)
    assert price == pytest.approx(71.43, abs=0.01)
    assert pf.net_at(price, 50.0, ad_rate=0.08) == pytest.approx(pf.TARGET_MARGIN_PCT * price)


def test_shipping_counts_as_cost():
    assert pf.floor_price(40.0, shipping=10.0, ad_rate=0.08) == pytest.approx(
        pf.floor_price(50.0, ad_rate=0.08))


def test_selling_below_breakeven_loses_money():
    assert pf.net_at(60.0, 50.0, ad_rate=0.08) < 0


def test_impossible_deductions_raise_instead_of_pricing_negative():
    with pytest.raises(ValueError):
        pf.breakeven_price(50.0, ad_rate=0.9)
    with pytest.raises(ValueError):
        pf.floor_price(50.0, ad_rate=0.8)


def test_clamp_raises_low_margins_and_leaves_high_ones():
    assert pf.clamp_margin(0.10, ad_rate=0.08) == (pytest.approx(0.17), True)
    assert pf.clamp_margin(0.22, ad_rate=0.08) == (0.22, False)
    assert pf.clamp_margin(0.17, ad_rate=0.08)[1] is False


def test_clamp_treats_garbage_as_the_floor():
    for bad in (None, "", "abc"):
        value, clamped = pf.clamp_margin(bad, ad_rate=0.08)
        assert value == pytest.approx(0.17) and clamped is True


def test_reversed_sale_is_not_a_pricing_loss():
    # Buyer refunded: we kept $1 on goods that cost $20 -> not a mispriced sale.
    assert pf.is_sale_reversed({}, revenue=1.00, cost=20.0) is True
    assert pf.is_sale_reversed({}, revenue=25.0, cost=20.0) is False
    assert pf.is_sale_reversed({}, revenue=5.0, cost=0.0) is False


def test_reversed_sale_reads_cents_from_the_order():
    order = {"amount_paid": 100,
             "zinc_response_blob": {"price_components": {"converted_payment_total": 2000}}}
    assert pf.is_sale_reversed(order) is True


def test_recovered_cost_sources():
    assert pf.recovered_cost({"refund_amount": 1494}) == pytest.approx(14.94)
    email = {"zinc_response_blob": {"status_updates": ["We have processed your refund of $14.94 for"]}}
    assert pf.recovered_cost(email) == pytest.approx(14.94)
    marker = {"summary_state": {"return": {"code": "immediate_refund_issued"}},
              "zinc_response_blob": {"price_components": {"converted_payment_total": 1800}}}
    assert pf.recovered_cost(marker) == pytest.approx(18.00)
    assert pf.recovered_cost({"amount_paid": 2500}) == 0.0
