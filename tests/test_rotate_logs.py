"""rotate_logs.archive_old: old run logs go into monthly zips, and nothing is lost."""
import os
import time
import zipfile

import rotate_logs as rl

NOW = time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1))
DAY = 86400


def _make(path, text, age_days):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))


def test_old_files_are_zipped_by_month_and_recent_ones_stay(tmp_path):
    here = str(tmp_path)
    _make(os.path.join(here, "logs", "airotate_old.log"), "old run\n" * 50, 45)
    _make(os.path.join(here, "logs", "order_nudge_older.log"), "older\n", 80)
    _make(os.path.join(here, "logs", "airotate_recent.log"), "recent\n", 3)
    _make(os.path.join(here, "logs", "run_summary_old.json"), "{}", 45)
    _make(os.path.join(here, "error_description_1.html"), "<p>x</p>", 45)
    _make(os.path.join(here, "keep_me.py"), "print(1)", 400)

    moved, freed = rl.archive_old(now=NOW, here=here)

    assert moved == 4 and freed > 0
    assert os.path.exists(os.path.join(here, "logs", "airotate_recent.log"))
    assert os.path.exists(os.path.join(here, "keep_me.py"))
    assert not os.path.exists(os.path.join(here, "logs", "airotate_old.log"))
    assert not os.path.exists(os.path.join(here, "error_description_1.html"))
    arch = os.path.join(here, "logs", "archive")
    with zipfile.ZipFile(os.path.join(arch, "logs_2026-10.zip")) as z:
        assert z.read("airotate_old.log").decode() == "old run\n" * 50
    with zipfile.ZipFile(os.path.join(arch, "logs_2026-09.zip")) as z:
        assert z.namelist() == ["order_nudge_older.log"]
    assert os.path.exists(os.path.join(arch, "run_summaries_2026-10.zip"))
    assert os.path.exists(os.path.join(arch, "error_descriptions_2026-10.zip"))


def test_running_twice_adds_to_the_same_zip(tmp_path):
    here = str(tmp_path)
    _make(os.path.join(here, "logs", "a.log"), "a", 45)
    rl.archive_old(now=NOW, here=here)
    _make(os.path.join(here, "logs", "b.log"), "b", 44)
    assert rl.archive_old(now=NOW, here=here)[0] == 1
    with zipfile.ZipFile(os.path.join(here, "logs", "archive", "logs_2026-10.zip")) as z:
        assert sorted(z.namelist()) == ["a.log", "b.log"]


def test_original_is_kept_when_the_zip_cannot_be_written(tmp_path, monkeypatch):
    here = str(tmp_path)
    path = os.path.join(here, "logs", "a.log")
    _make(path, "a", 45)

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(rl.zipfile, "ZipFile", broken)
    assert rl.archive_old(now=NOW, here=here) == (0, 0)
    assert os.path.exists(path)


def test_nothing_to_do_creates_nothing(tmp_path):
    here = str(tmp_path)
    _make(os.path.join(here, "logs", "fresh.log"), "x", 1)
    assert rl.archive_old(now=NOW, here=here) == (0, 0)
    assert not os.path.exists(os.path.join(here, "logs", "archive"))
