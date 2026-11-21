"""test_hold.py: one store-wide change at a time."""
import json
import datetime

import pytest

import test_hold as th


def _plan(tmp_path, monkeypatch, started_days_ago, read_in_days, frozen=("ad_cap", "margin_guard")):
    today = datetime.date.today()
    p = tmp_path / "test_plan.json"
    p.write_text(json.dumps({"current": {
        "change": "floor margin 17%",
        "started": (today - datetime.timedelta(days=started_days_ago)).isoformat(),
        "read_on": (today + datetime.timedelta(days=read_in_days)).isoformat(),
        "frozen": list(frozen)}}))
    monkeypatch.setattr(th, "PLAN", str(p))


def test_listed_levers_are_frozen_during_the_test(tmp_path, monkeypatch):
    _plan(tmp_path, monkeypatch, 3, 11)
    assert th.frozen("ad_cap") and th.frozen("margin_guard")
    assert not th.frozen("sourcing_weights")
    assert "day 3" in th.status_line() and "ad_cap" in th.status_line()


def test_levers_stay_frozen_after_the_read_date(tmp_path, monkeypatch):
    # Otherwise the next change in the queue would start itself the day this one ends.
    _plan(tmp_path, monkeypatch, 20, -6)
    assert th.frozen("ad_cap")
    assert "READY TO READ" in th.status_line()


def test_missing_plan_freezes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(th, "PLAN", str(tmp_path / "nope.json"))
    assert not th.frozen("ad_cap")
    assert "no test plan" in th.status_line()


@pytest.mark.parametrize("content", ["{not json", "{}", '{"current": {"change": "x"}}',
                                     '{"current": {"change": "x", "started": "soon", "read_on": "later"}}'])
def test_broken_plan_freezes_nothing(tmp_path, monkeypatch, content):
    p = tmp_path / "test_plan.json"
    p.write_text(content)
    monkeypatch.setattr(th, "PLAN", str(p))
    assert not th.frozen("ad_cap")


def test_the_real_plan_file_is_valid():
    plan = json.load(open(th.PLAN, encoding="utf-8"))
    cur = plan["current"]
    datetime.date.fromisoformat(cur["started"])
    datetime.date.fromisoformat(cur["read_on"])
    known = {"ad_cap", "pricing_rules", "margin_guard", "sourcing_weights"}
    assert set(cur["frozen"]) <= known
    for q in plan.get("queue", []):
        assert set(q.get("frozen", [])) <= known
