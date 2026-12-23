"""Offline regression check. No browser connection or Amazon requests."""
import inspect
from unittest.mock import Mock, patch

import amazon_order as order
import amazon_session as session


def main():
    for module, names in (
        (session, ("move_to", "hit_test", "click")),
        (order, ("read_active_cart", "fill_address_form", "wait_for_human")),
    ):
        for name in names:
            assert callable(getattr(module, name)), name
    assert 'step("add_skipped",' in inspect.getsource(order.run)
    assert inspect.signature(order.wait_for_human).parameters["auto_clear"].default is True
    assert '"--no-auto-clear"' in inspect.getsource(order.main)
    print("PASS imports, critical functions, add_skipped, auto-clear default and opt-out")

    page = Mock()
    el = page.query_selector.return_value
    el.bounding_box.return_value = dict(x=100, y=20, width=80, height=30)
    page.evaluate.return_value = {"ok": True}
    with patch.object(session, "pace"), patch.object(session.time, "sleep"), patch.object(
        session, "classify", return_value=session.OK
    ):
        assert session.click(page, "#add-to-cart-button") == session.OK
        assert [c[0] for c in page.mouse.method_calls] == ["move", "down", "up"]
        move = page.mouse.move.call_args
        x, y = move.args
        assert abs(x - 140) <= 3 and abs(y - 35) <= 3 and move.kwargs["steps"] > 1
        assert page.evaluate.call_args.args[1] == [el, (x, y)]
        el.bounding_box.return_value = None
        assert session.move_to(page, el) is None
    print("PASS mock add-to-cart move, hit-test at pointer, down/up, missing box")


if __name__ == "__main__":
    main()
