"""rotate_logs.remove_old: old run logs are deleted; nothing else is touched."""
import os
import time

import rotate_logs as rl

NOW = time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1))
DAY = 86400


def _make(path, text, age_days):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))


def test_old_logs_go_and_recent_ones_stay(tmp_path):
    here = str(tmp_path)
    old = [os.path.join(here, "logs", "airotate_old.log"),
           os.path.join(here, "logs", "run_summary_old.json"),
           os.path.join(here, "logs", "archive", "logs_2026-06.zip"),
           os.path.join(here, "error_description_1.html"),
           os.path.join(here, "test_ebay_utils_20260101_000000.log")]
    recent = [os.path.join(here, "logs", "airotate_recent.log"),
              os.path.join(here, "ebay_ads_automation.log"),
              os.path.join(here, "error_description_2.html")]
    for p in old:
        _make(p, "x" * 100, 45)
    for p in recent:
        _make(p, "y", 3)

    removed, freed = rl.remove_old(now=NOW, here=here)

    assert removed == len(old) and freed == 100 * len(old)
    assert not any(os.path.exists(p) for p in old)
    assert all(os.path.exists(p) for p in recent)


def test_only_log_patterns_are_touched(tmp_path):
    here = str(tmp_path)
    keep = [os.path.join(here, "old_script.py"), os.path.join(here, "credentials.txt"),
            os.path.join(here, "listing_config.bat"), os.path.join(here, "notes.json"),
            os.path.join(here, "logs", "notes.txt"),
            os.path.join(here, "tests", "sub.log"), os.path.join(here, "..", "data_x.log")]
    for p in keep:
        _make(p, "keep", 400)
    assert rl.remove_old(now=NOW, here=here) == (0, 0)
    assert all(os.path.exists(p) for p in keep)


def test_age_boundary(tmp_path):
    here = str(tmp_path)
    _make(os.path.join(here, "logs", "a.log"), "a", rl.KEEP_DAYS - 1)
    _make(os.path.join(here, "logs", "b.log"), "b", rl.KEEP_DAYS + 1)
    assert rl.remove_old(now=NOW, here=here)[0] == 1
    assert os.path.exists(os.path.join(here, "logs", "a.log"))


def test_a_file_that_cannot_be_removed_is_skipped(tmp_path, monkeypatch):
    here = str(tmp_path)
    _make(os.path.join(here, "logs", "locked.log"), "a", 45)
    _make(os.path.join(here, "logs", "free.log"), "b", 45)
    real = os.remove

    def remove(path):
        if path.endswith("locked.log"):
            raise PermissionError("in use")
        real(path)
    monkeypatch.setattr(rl.os, "remove", remove)
    assert rl.remove_old(now=NOW, here=here)[0] == 1
    assert os.path.exists(os.path.join(here, "logs", "locked.log"))
