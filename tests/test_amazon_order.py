"""Offline checkout DOM tests. Never attach to the shared shopping profile."""
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

import amazon_order as order


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=p.chromium.executable_path)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page()
    try:
        yield tab
    finally:
        tab.close()


@pytest.mark.parametrize("html", [
    '<button>Save gift options and continue</button>',
    '<input type=submit aria-label="Save gift options">',
    '<input type=submit aria-labelledby="announce"><span id=announce>Save gift options</span>',
    '<input type=submit data-csa-c-slot-id="checkout-secondary-continue-giftselect">',
    '<div id=checkout-gift-options-panel class=expanded><button>Continue</button></div>',
])
def test_gift_action(page, html):
    page.set_content('<button hidden>Save gift options</button>'
                     '<button disabled>Save gift options</button>'
                     '<button>Place your order</button><div style="height:2000px"></div>' + html)
    sel = order._gift_save(page)
    assert sel and page.locator(sel).count() == 1
    assert "Place" not in page.locator(sel).inner_text()


def test_no_generic_actions_or_hidden_order(page):
    page.set_content('<button>Continue</button><button>Save for later</button>'
                     '<button hidden>Place your order</button><button>Buy now</button>'
                     '<p>When you click Place your order</p><a>Add gift options</a>')
    assert not order._gift_save(page)
    assert not order._place_button(page)
    assert not order._saved_gift(page)


def test_gift_to_review(page, monkeypatch):
    page.set_content("""
        <div id=checkout-gift-options-panel class=expanded>
          <label><input type=checkbox name="includeReceipt.0">This item is a gift</label>
          <label><input type=checkbox name="wrap.0">Wrap</label>
          <button onclick="const p=this.parentElement; p.className='';
            p.innerHTML='Gift options: Message: Enjoy!'; document.querySelector('#placeOrder').hidden=false">
            Save gift options</button>
        </div>
        <input hidden id=placeOrder name=placeYourOrder1 type=submit>
    """)
    monkeypatch.setattr(order.S, "pace", lambda *args: None)
    assert not order._place_button(page)
    steps = []
    order._finish_gift(page, True, lambda name, *args: steps.append(name))
    assert steps == ["gift_receipt", "gift_saved"]
    assert order._saved_gift(page) and order._place_button(page)


def test_cart_and_address(page):
    page.set_content("""
      <div id=sc-active-cart><div data-asin=A><input name=quantity value=1></div></div>
      <div id=sc-saved-cart><div data-asin=B data-itemtype=saved></div></div>
      <div id=checkout-delivery-address-panel>Test Name, 1 Test St, Portland, OR 97217-1234</div>
    """)
    assert order.read_active_cart(page)["items"] == [{"asin": "A", "qty": 1}]
    a = SimpleNamespace(name="Test Name", address="1 Test St", city="Portland", state="OR", zip="97217")
    assert order.shipto_ok(order.read_shipto(page, a))
    a.name = "Wrong Name"
    assert not order.shipto_ok(order.read_shipto(page, a))


def test_fill_and_read_back(page, monkeypatch):
    page.set_content(''.join('<input id="address-ui-widgets-enterAddress' + name + '">'
                             for name in ("FullName", "Line1", "City", "PostalCode"))
                     + '<select id=enterAddressStateOrRegion><option>WA</option><option>OR</option></select>')
    monkeypatch.setattr(order.S, "pace", lambda *args: None)
    a = SimpleNamespace(name="Test Name", address="1 Test St", city="Portland", state="OR", zip="97217")
    assert order._fill_address_fields(page, a)


@pytest.mark.parametrize("cap,review,status", [
    (1, True, "over_max_price"), (15, False, "dry_run_ok"),
    (13, True, "over_max_price"), (15, True, "dry_run_ok"),
])
def test_price_and_no_submit(monkeypatch, cap, review, status):
    from unittest.mock import MagicMock

    page = MagicMock(url="https://www.amazon.com/checkout/")
    page.query_selector.side_effect = lambda selector: "proceedToRetailCheckout" in selector
    monkeypatch.setattr(order, "sync_playwright", MagicMock())
    monkeypatch.setattr(order.S, "ensure", lambda *args, **kwargs: (None, None, page))
    monkeypatch.setattr(order.S, "classify", lambda p: order.S.OK)
    monkeypatch.setattr(order.S, "goto", lambda *args, **kwargs: order.S.OK)
    monkeypatch.setattr(order, "_product_page", lambda *args, **kwargs: order.S.OK)
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    monkeypatch.setattr(order, "read_pdp", lambda *args: dict(
        title="Test", price_text="$12.00", asin_on_page=True, buybox=True))
    monkeypatch.setattr(order, "read_active_cart", lambda p: dict(
        found_root=True, items=[dict(asin="A", qty=1)], subtotal="12.00"))
    monkeypatch.setattr(order, "read_shipto", lambda *args: dict.fromkeys(
        ["name", "street", "city", "state", "zip"], True))
    monkeypatch.setattr(order, "_gift_save", lambda p: None)
    monkeypatch.setattr(order, "_saved_gift", lambda p: False)
    monkeypatch.setattr(order, "_place_button", lambda p: "#placeOrder")
    page.evaluate.side_effect = [dict(place=True), dict(order_total="14.00", eta="the next 1")]
    clicks = []
    def click(p, selector, why, **kwargs):
        clicks.append(why)
        return order.S.OK

    monkeypatch.setattr(order.S, "click", click)
    result = order.run(SimpleNamespace(
        execute=False, review=review, gift=False, asin="A", qty=1, max_price=cap,
        name="Test", address="Test", city="Portland", state="OR", zip="97217",
        no_auto_clear=False, no_launch=False, port=None, profile=None,
        gate_timeout=1800, gate_poll=15))
    assert result["status"] == status
    assert result["eta"] is None
    assert not result["submission_attempted"]
    assert clicks == (["proceed to checkout"] if review and cap >= 12 else [])


def test_cart_checkbox_replaced_after_click(page, monkeypatch):
    monkeypatch.setattr(order.S, "pace", lambda *args: None)
    page.set_content("""
      <label><input type=checkbox id=sc-buy-box-gift-checkbox
        onchange="this.outerHTML='<input type=checkbox id=sc-buy-box-gift-checkbox checked>'">
        This order contains a gift</label>
    """)
    box = page.locator("#sc-buy-box-gift-checkbox")
    order._check_gift(page, box)
    assert box.is_checked()


def test_reuse_and_launch_shared_profile(monkeypatch):
    from unittest.mock import Mock

    context = Mock()
    tab = Mock(url="https://www.amazon.com/")
    context.pages = [tab]
    launch = Mock(return_value=True)
    monkeypatch.setattr(order.S, "launch_chrome", launch)
    monkeypatch.setattr(order.S, "attach", lambda *args: (None, context))
    monkeypatch.setattr(order.S, "cdp_up", lambda *args: True)
    assert order.S.ensure(None)[2] is tab
    launch.assert_not_called()
    monkeypatch.setattr(order.S, "cdp_up", lambda *args: False)
    assert order.S.ensure(None)[2] is tab
    launch.assert_called_once()
    context.new_page.assert_not_called()

@pytest.mark.parametrize("html", [
    "<title>Robot Check</title>",
    "<p>Enter the characters you see below</p>",
    "<p>We detected unusual traffic</p>",
    "<p>Automated access to Amazon</p>",
    "<input id=captchacharacters>",
    "<button aria-label='I am human'>Verify</button>",
    "<form id=checkpointForm><button>Continue</button></form>",
    "<p>Click Continue to enter the site</p><button>Continue</button>",
    "<iframe srcdoc='<button>I am human</button>'></iframe>",
])
def test_gate_variants(page, html):
    page.set_content(html)
    assert order._gate(page)


@pytest.mark.parametrize("html", [
    "<button>Continue</button>",
    "<input id=ap_email><button>Continue</button>",
    "<div id=checkout-gift-options-panel><button>Continue</button></div>",
    "<h2>Payment method</h2><button>Continue</button>",
    "<div role=dialog>Added to cart<button>Continue shopping</button></div>",
    "<button hidden>I am human</button><button>Place your order</button>",
])
def test_ordinary_controls_are_not_gates(page, html):
    page.set_content(html)
    assert not order._gate(page)


def test_two_step_clear_and_mouse_move(page, monkeypatch):
    page.set_content("""<form id=checkpointForm>
        <label><input type=checkbox>I am human</label>
        <button type=button onclick="this.form.remove()">Continue shopping</button></form>
        <script>window.events=[];
        for (const event of ['mousemove','click'])
            document.addEventListener(event,e=>events.push(event+e.target.tagName))</script>""")
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    assert order.wait_for_human(page, 30, 1) == order.S.BLOCKED
    from itertools import groupby
    assert [event for event, _ in groupby(page.evaluate("events"))] == ["mousemoveINPUT", "clickINPUT", "mousemoveBUTTON", "clickBUTTON"]


@pytest.mark.parametrize("auto,limit,expected", [(False, 30, 0), (True, 0, 0), (True, 30, 4)])
def test_manual_wait_survives_budget(page, monkeypatch, capsys, auto, limit, expected):
    page.set_content('<button onclick="window.presses++">I am human</button>'
                     '<script>window.presses=0</script>')
    polls = []
    def tick(_):
        polls.append(1)
        if len(polls) == 6:
            page.set_content("<p>Cleared</p>")
        assert len(polls) <= 6
    monkeypatch.setattr(order.time, "sleep", tick)
    assert order.wait_for_human(page, limit, 1, auto) == order.S.BLOCKED
    assert page.evaluate("window.presses") == expected
    assert "WAITING for Randy" in capsys.readouterr().out


def test_gate_during_poll_resumes_same_probe(page, monkeypatch):
    stage = "review"
    page.set_content("<p>Waiting</p>")
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    reads = []
    def probe():
        reads.append(stage)
        if len(reads) == 1:
            page.set_content("""<button onclick="this.remove()">I am human</button>""")
            return "stale"
        return stage
    assert order._wait_address(page, probe) == stage
    assert reads == [stage, stage]


@pytest.mark.parametrize("mode,confirmation,expected", [
    ("dry", "", "dry_run_ok"), ("review", "", "dry_run_ok"),
    ("execute", "Order placed 111-1111111-1111111", "ordered"),
    ("execute", "Your order 111-1111111-1111111", "placed_unconfirmed"),
    ("execute", "Order placed", "placed_unconfirmed"),
    ("late", "Order placed 111-1111111-1111111", "ordered"),
    ("before", "Order placed 111-1111111-1111111", "ordered"),
    ("lost", "Order placed 111-1111111-1111111", "ordered"),
])
def test_offline_order_with_interruptions(page, monkeypatch, mode, confirmation, expected, tmp_path):
    """Use only local HTML. No CDP, navigation, credentials or real submissions."""
    from unittest.mock import MagicMock
    monkeypatch.setattr(order, "sync_playwright", MagicMock())
    monkeypatch.setattr(order.S, "ensure", lambda *args, **kwargs: (None, None, page))
    monkeypatch.setattr(order.S, "pace", lambda *args: None)
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    monkeypatch.setattr(order, "DIAG_DIR", str(tmp_path))
    steps = []
    def show(stage, html):
        steps.append(stage)
        page.set_content(html + '<button onclick="this.remove()">I am human</button>' + ' ' + 'x'*2100)
    show("attach", "")
    def navigate(p, url, why):
        show(why, ('<div id=productTitle>Test A</div><span id=price_inside_buybox>$10.00</span>'
                   '<button id=add-to-cart-button>Add</button>' if "product" in why else
                   '<div id=sc-active-cart>' + ('<div data-asin=A><input name=quantity value=1></div>'
                   if "post-add" in why else '') + '</div><input type=submit name=proceedToRetailCheckout value=Checkout>'))
        return order.S.OK
    monkeypatch.setattr(order, "_product_page", navigate)
    monkeypatch.setattr(order.S, "goto", navigate)
    def click(p, selector, why, before_press):
        if why == "place order" and mode == "before" and "interrupt" not in steps:
            steps.append("interrupt")
            p.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
                '<button onclick="this.remove()">I am human</button>')""")
        before_press()
        assert not order._gate(p)
        if why == "place order":
            if mode == "late":
                steps.append(why)
                p.set_content("pending")
                monkeypatch.setattr(order.S, "pace", lambda *args: show("late", confirmation))
            else:
                show(why, confirmation)
            if mode == "lost":
                raise RuntimeError("lost response")
        elif why == "add to cart":
            show(why, "Added")
        else:
            show(why, '<div id=checkout-delivery-address-panel>Test Name 1 Test St Portland OR 97217</div>'
                 '<button id=placeOrder>Place your order</button>Order total: $11.00')
        return order.S.OK
    monkeypatch.setattr(order.S, "click", click)
    # Local about:blank has no product/cart URL. Only the destination check is mocked.
    from unittest.mock import PropertyMock, patch
    with patch.object(type(page), "url", new_callable=PropertyMock, return_value="https://www.amazon.com/cart/A"):
        result = order.run(SimpleNamespace(
            execute=mode in ("execute", "lost", "late", "before"), review=mode=="review", gift=False,
            asin="A", qty=1, max_price=15, name="Test Name", address="1 Test St",
            city="Portland", state="OR", zip="97217", no_auto_clear=False,
            no_launch=False, port=None, profile=None, gate_timeout=30, gate_poll=1))
    assert result["status"] == expected
    assert result["submission_attempted"] == (mode in ("execute", "lost", "late", "before"))
    assert steps.count("place order") == int(result["submission_attempted"])
    assert steps.count("add to cart") == int(mode != "dry")
    if mode == "before":
        assert sum(row["step"] == "review" for row in result["steps"]) == 2
    if mode == "dry":
        assert steps == ["attach", "product page"]
    assert not order._gate(page)


def test_signin_challenge_leaves_password_for_randy(page, monkeypatch):
    page.set_content('<input id=ap_password type=password><button>Continue</button>'
                     '<button onclick="this.remove()">I am human</button>')
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    assert order._checkpoint(page) == order.S.BLOCKED
    assert not order._gate(page)
    assert page.locator("#ap_password").input_value() == ""
    assert page.get_by_text("Continue").count() == 1


def test_address_and_gift_click_interruptions(page, monkeypatch):
    monkeypatch.setattr(order.S, "pace", lambda *args: None)
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    page.set_content("""
        <script>
        function gate() {
          document.body.insertAdjacentHTML('beforeend','<button onclick="this.remove()">I am human</button>');
        }
        </script>
        <button id=change-delivery-link onclick="document.querySelector('#enterAddressLine1').hidden=false;gate()">Change</button>
        <input hidden id=enterAddressLine1 onclick="gate()">
        <div id=checkout-gift-options-panel class=expanded>
          <label><input type=checkbox name="includeReceipt.0" onchange="gate()">This item is a gift</label>
          <button onclick="this.parentElement.className='';gate();this.parentElement.innerHTML='Gift receipt'">
          Save gift options</button>
        </div>""")
    epoch = getattr(page, "_order_epoch", 0)
    assert order._open_address_list(page)
    assert order._type_field(page, order.ADDR_FIELDS["street"], "1 Test St", "street")
    order._finish_gift(page, True, lambda *_: None)
    assert order._saved_gift(page)
    assert page._order_epoch == epoch + 4


def test_payment_wait_ignores_normal_continue(page, monkeypatch):
    page.set_content('<h2>Payment method</h2><button onclick="window.bad=true">Continue</button>')
    def tick(_):
        if not page.locator("#placeOrder").count():
            page.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
                '<form id=checkpointForm><button type=button onclick="this.form.remove()">Continue</button></form>'
                + '<button id=placeOrder>Place your order</button>')""")
    monkeypatch.setattr(order.time, "sleep", tick)
    assert order._wait_address(page, lambda: order._place_button(page))
    assert not page.evaluate("window.bad")
    assert not order._gate(page)


def test_never_use_order_submit_as_checkpoint_continue(page):
    page.set_content('<form id=checkpointForm><div id=placeYourOrder>'
                     '<input type=submit value=Continue></div></form>')
    assert order._gate(page)[1] == "manual"


def test_no_auto_clear_from_cli(monkeypatch):
    args = []
    monkeypatch.setattr(order, "run", lambda a: args.append(a) or {"status": "dry_run_ok"})
    required = "--asin A --name Test --address Test --city Test --state OR --zip 97217 --max-price 15".split()
    for flags in ([], ["--no-auto-clear"], ["--review"], ["--execute"]):
        assert order.main(required + flags) == 0
    assert [(a.no_auto_clear, a.review, a.execute) for a in args] == [
        (False, False, False), (True, False, False), (False, True, False), (False, False, True)]


def test_navigation_retry_is_bounded_and_rechecked(page, monkeypatch):
    monkeypatch.setattr(order.time, "sleep", lambda _: None)
    calls = []
    def navigate(p, url, why):
        calls.append(why)
        p.set_content('<button onclick="this.remove()">I am human</button>')
        return order.S.GATE
    assert order._navigate(page, "unused", "product", "/dp/A", navigate) == order.S.BLOCKED
    assert calls == ["product", "product"]
    assert not order._gate(page)
