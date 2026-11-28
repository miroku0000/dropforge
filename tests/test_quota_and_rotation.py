"""Step 8's per-run cap, the rotation that makes it fair, and loud quota failure.

WHY: on 2026-11-27 Step 8 walked all 5,689 active listings, one GetItem each,
and spent the entire daily eBay allowance. The next morning Steps 6d, 8 and 10
all did nothing -- and all three reported it as "no active listings" and exited
0, so airotate's `if errorlevel 1` never fired. The policy gate was starved in
the same week two listings were hidden for content it exists to strip.
"""
import json

import pytest

import quota_guard as Q
import step8_rotation as R


# ------------------------------------------------------------- quota detection
@pytest.mark.parametrize("blob", [
    "<ErrorCode>518</ErrorCode>",
    "Code: 518, Call usage limit has been reached.",
    "Your application has exceeded usage limit on this call",
    "call usage limit",
    {"Ack": "Failure", "Errors": {"ErrorCode": "518", "ShortMessage": "Call usage limit"}},
    {"Errors": [{"ErrorCode": "518"}]},
])
def test_quota_errors_are_detected(blob):
    assert Q.is_quota_error(blob) is True


@pytest.mark.parametrize("blob", [
    None, "", "everything fine", "<ErrorCode>21919303</ErrorCode>",
    {"Ack": "Success"},
    {"Errors": [{"ErrorCode": "931", "ShortMessage": "invalid token"}]},
    "Code: 5180 something else",
])
def test_non_quota_things_are_not_detected(blob):
    assert Q.is_quota_error(blob) is False


def test_raise_if_quota_raises_only_on_quota():
    with pytest.raises(Q.QuotaExhausted):
        Q.raise_if_quota("<ErrorCode>518</ErrorCode>", "GetItem")
    Q.raise_if_quota("<ErrorCode>931</ErrorCode>", "GetItem")   # must not raise


def test_the_exception_says_it_is_not_an_empty_result():
    """The whole point: this must never read as 'nothing to do'."""
    e = Q.QuotaExhausted("GetMyeBaySelling", "Code: 518")
    msg = str(e)
    assert "QUOTA EXHAUSTED" in msg
    assert "NOT an empty result" in msg
    assert "GetMyeBaySelling" in msg


def test_report_and_exit_returns_a_distinct_nonzero_code():
    code = Q.report_and_exit(Q.QuotaExhausted("GetItem"))
    assert code == Q.QUOTA_EXIT_CODE == 2      # distinct from ordinary failure (1)


# ----------------------------------------------------------------- rotation
def _ls(n, start=1):
    return [{"ItemID": str(1000 + i)} for i in range(start - 1, start - 1 + n)]


def test_slice_is_capped(tmp_path):
    st = str(tmp_path / "rot.json")
    take, _state, info = R.next_slice(_ls(5000), 800, st)
    assert len(take) == 800
    assert info["total"] == 5000
    assert info["remaining_after"] == 4200


def test_rotation_advances_and_does_not_repeat(tmp_path):
    st = str(tmp_path / "rot.json")
    listings = _ls(2000)
    seen = []
    state = None
    for _ in range(2):
        take, state, _i = R.next_slice(listings, 800, st)
        R.mark_done(state, take, st)
        seen += [l["ItemID"] for l in take]
    assert len(seen) == 1600
    assert len(set(seen)) == 1600, "a listing was processed twice in one cycle"


def test_a_full_cycle_covers_every_listing_then_restarts(tmp_path):
    st = str(tmp_path / "rot.json")
    listings = _ls(1000)
    covered = set()
    for _ in range(4):           # 4 x 300 > 1000
        take, state, info = R.next_slice(listings, 300, st)
        R.mark_done(state, take, st)
        covered |= {l["ItemID"] for l in take}
    assert covered == {l["ItemID"] for l in listings}, "cycle did not cover the catalogue"
    # next call must start a fresh cycle
    _take, _state, info = R.next_slice(listings, 300, st)
    assert info["wrapped"] is True
    assert info["cycle"] >= 2


def test_rotation_survives_a_catalogue_that_changes_size(tmp_path):
    """An offset cursor silently skips listings when the store shrinks or grows;
    ID-based rotation must not."""
    st = str(tmp_path / "rot.json")
    day1 = _ls(1000)
    take1, s1, _ = R.next_slice(day1, 400, st)
    R.mark_done(s1, take1, st)
    # overnight: 300 culled from the front, 200 new ones appended
    day2 = day1[300:] + _ls(200, start=5000)
    take2, s2, _ = R.next_slice(day2, 400, st)
    R.mark_done(s2, take2, st)
    assert not ({l["ItemID"] for l in take2} & {l["ItemID"] for l in take1}), \
        "re-processed a listing already done this cycle"


def test_zero_or_none_means_no_cap_and_resets_the_cycle(tmp_path):
    st = str(tmp_path / "rot.json")
    listings = _ls(50)
    take, state, info = R.next_slice(listings, 0, st)
    assert len(take) == 50 and info["wrapped"] is True
    take2, _s, _i = R.next_slice(listings, None, st)
    assert len(take2) == 50


def test_state_file_is_written_and_reloadable(tmp_path):
    st = str(tmp_path / "rot.json")
    take, state, _ = R.next_slice(_ls(100), 10, st)
    R.mark_done(state, take, st)
    on_disk = json.load(open(st))
    assert len(on_disk["done"]) == 10
    assert R.load_state(st)["done"] == on_disk["done"]


def test_corrupt_state_file_does_not_crash(tmp_path):
    """The disk filled on 2026-11-27 and truncated a state file mid-write."""
    st = tmp_path / "rot.json"
    st.write_text('{"done": [1,2,3', encoding="utf-8")
    state = R.load_state(str(st))
    assert state["done"] == []
    take, _s, _i = R.next_slice(_ls(10), 5, str(st))
    assert len(take) == 5


def test_default_slice_is_800():
    assert R.DEFAULT_SLICE == 800


def test_summary_line_mentions_cycle_and_counts():
    line = R.summary_line({"total": 5000, "taken": 800, "cycle": 3,
                           "wrapped": False, "remaining_after": 4200})
    assert "cycle 3" in line and "800" in line and "5000" in line and "4200" in line
