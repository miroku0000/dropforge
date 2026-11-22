"""parse_note_cost: the COGS figure read off a manual-fulfilment order note.

Every profit number Randy sees routes through pnl_month.cost_of(), and for an
order PriceYak did not fulfil the only cost record is the free-text note. So a
misread here lands directly in the daily P&L and the margin guard.
"""
import pytest

from pnl_month import parse_note_cost


def test_explicit_equals_wins_over_digits_in_a_reference():
    # The real 2026-11-22 Caydo note. "155" lives inside the order ref
    # YK-0VX155G; the cost is the $57.99 after "cost =".
    note = ("Manual fulfilment - Caydo direct (caydofun.com) 2026-11-22, "
            "cost = $57.99 (item 47.99 + shipping 10.00). "
            "Caydo order ref YK-0VX155G. Shipping direct to buyer.")
    assert parse_note_cost(note) == pytest.approx(57.99)


def test_fallback_takes_the_dollar_marked_amount_not_a_bare_ref():
    # No "=" and no "for", so the $-marked fallback decides. The bare 155 in the
    # reference must not win just because it is the largest number present.
    note = "Ordered direct, ref YK0VX155G, paid $47.99 incl shipping"
    assert parse_note_cost(note) == pytest.approx(47.99)


def test_no_dollar_marker_means_no_cost_found():
    # Digits everywhere, none of them money -> None, so cost_of() reports
    # source 'none' and the order is flagged for input rather than guessed at.
    note = "Ordered direct 2026-11-22, ref YK0VX155G, tracking 1Z999AA10123456784"
    assert parse_note_cost(note) is None


def test_bare_digits_alone_are_never_a_cost():
    assert parse_note_cost("ref ABC12345") is None
    assert parse_note_cost("") is None


def test_dollar_amounts_still_parse_without_explicit_wording():
    assert parse_note_cost("cost $244.00") == pytest.approx(244.0)
    assert parse_note_cost("paid $57.99 and $47.99") == pytest.approx(57.99)


def test_equals_and_for_branches_are_unchanged():
    # Both are anchored by wording and tried before the fallback, so they still
    # accept an unmarked amount.
    assert parse_note_cost("97.99*2=195.98") == pytest.approx(195.98)
    assert parse_note_cost("ordered for 244") == pytest.approx(244.0)
