import ai_ebay_cap_reclaim as cr


def test_price_rules_pause_only_with_plentiful_known_headroom():
    assert cr.price_rules_paused(141692.63)
    assert not cr.price_rules_paused(cr.PRICE_RULES_PAUSED_ABOVE)
    assert not cr.price_rules_paused(2500)
    assert not cr.price_rules_paused(None)        # unknown headroom: rules run as before
