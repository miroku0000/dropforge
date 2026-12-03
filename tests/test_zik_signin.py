# -*- coding: utf-8 -*-
"""ensure_signed_in must not depend on the URL containing /login.

An expired Zik session bounced /zik-pro?tab=autopilot to **/dashboard**, so the
old `if "/login" in page.url` guard never fired and google_sign_in() was never
called -- 8 consecutive mornings of skipped scans while the run reported
"Zik signed out" without attempting a fix.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_zik_autopilot_scan as Z


class FakeLocator:
    def __init__(self, n): self._n = n
    def count(self): return self._n
    @property
    def first(self): return self
    def click(self): pass


class FakePage:
    """Minimal page: `scan_after` controls whether the control appears post-login."""
    def __init__(self, url, scan_now=0, scan_after=0):
        self.url = url
        self._scan = scan_now
        self._scan_after = scan_after
        self.gotos = []
        self.signed_in_called = False
    def get_by_text(self, text, exact=False):
        return FakeLocator(self._scan if text == "Start New Scan" else 0)
    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = url
        if url == Z.AUTOPILOT_URL and self.signed_in_called:
            self._scan = self._scan_after
    def wait_for_timeout(self, ms): pass


def _patch_signin(monkeypatch, succeed=True):
    def fake(page, timeout_s=40):
        page.signed_in_called = True
        return succeed
    monkeypatch.setattr(Z, "google_sign_in", fake)


def test_usable_page_short_circuits(monkeypatch):
    _patch_signin(monkeypatch)
    pg = FakePage(Z.AUTOPILOT_URL, scan_now=1)
    assert Z.ensure_signed_in(pg) is True
    assert pg.gotos == [], "must not navigate when the page already works"
    assert pg.signed_in_called is False


def test_dashboard_bounce_still_triggers_sign_in(monkeypatch):
    """The regression: /dashboard, not /login, and the control is missing."""
    _patch_signin(monkeypatch)
    pg = FakePage("https://app.zikanalytics.com/dashboard", scan_now=0, scan_after=1)
    assert Z.ensure_signed_in(pg) is True
    assert pg.signed_in_called is True, "sign-in must be attempted on a /dashboard bounce"
    assert Z.LOGIN_URL in pg.gotos
    assert Z.AUTOPILOT_URL in pg.gotos


def test_login_url_still_triggers_sign_in(monkeypatch):
    _patch_signin(monkeypatch)
    pg = FakePage("https://app.zikanalytics.com/login", scan_now=0, scan_after=1)
    assert Z.ensure_signed_in(pg) is True
    assert pg.signed_in_called is True


def test_returns_false_when_page_stays_unusable(monkeypatch):
    """Genuine page change: sign-in runs but the control never appears."""
    _patch_signin(monkeypatch)
    pg = FakePage("https://app.zikanalytics.com/dashboard", scan_now=0, scan_after=0)
    assert Z.ensure_signed_in(pg) is False
    assert pg.signed_in_called is True


def test_navigation_error_does_not_raise(monkeypatch):
    _patch_signin(monkeypatch)
    pg = FakePage("https://app.zikanalytics.com/dashboard", scan_now=0, scan_after=0)
    def boom(url, **kw): raise RuntimeError("net::ERR_TIMED_OUT")
    pg.goto = boom
    assert Z.ensure_signed_in(pg) is False
