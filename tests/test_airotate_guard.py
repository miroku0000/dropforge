# -*- coding: utf-8 -*-
"""Unit tests for airotate_guard: no chain is started, only lock/marker logic."""
import json, os, sys, time, importlib, tempfile, shutil
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def fresh(tmp, monkeypatch=None):
    import airotate_guard as g
    importlib.reload(g)
    g.DATA = tmp
    g.LOCK_DIR = os.path.join(tmp, "locks")
    g.LOCK = os.path.join(g.LOCK_DIR, "airotate.lock")
    g.MISSED = os.path.join(tmp, "airotate_missed.json")
    g.RUNS = os.path.join(tmp, "airotate_runs.jsonl")
    g._notify = lambda *a, **k: None          # never push during tests
    return g


def test_acquire_release_roundtrip():
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        assert g.acquire() == 0, "first acquire must succeed"
        assert os.path.exists(g.LOCK)
        assert g.release() == 0
        assert not os.path.exists(g.LOCK), "release must drop the lock"
        hist = open(g.RUNS, encoding="utf-8").read().strip().splitlines()
        assert len(hist) == 1 and "hours" in hist[0]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_live_lock_refuses_and_records_missed():
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        os.makedirs(g.LOCK_DIR, exist_ok=True)
        json.dump({"pid": os.getpid(), "started": "now", "started_epoch": time.time()},
                  open(g.LOCK, "w", encoding="utf-8"))
        assert g.acquire() == 1, "a live lock must refuse the start"
        assert os.path.exists(g.MISSED), "a refusal must record a missed run"
        assert "still running" in json.load(open(g.MISSED, encoding="utf-8"))["why"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_stale_lock_is_cleared():
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        os.makedirs(g.LOCK_DIR, exist_ok=True)
        json.dump({"pid": 999999999, "started": "old", "started_epoch": time.time() - 7200},
                  open(g.LOCK, "w", encoding="utf-8"))
        assert g.acquire() == 0, "a dead pid must be treated as a stale lock"
        assert not os.path.exists(g.MISSED), "a stale lock is not a missed run"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_release_emits_catchup_when_missed_is_fresh(capsys):
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        g.acquire()
        json.dump({"when": "x", "when_epoch": time.time() - 3600, "why": "test"},
                  open(g.MISSED, "w", encoding="utf-8"))
        g.release()
        out = capsys.readouterr().out
        assert "CATCHUP" in out, "a fresh missed run must trigger one catch-up"
        assert not os.path.exists(g.MISSED), "the marker must be consumed"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_release_drops_stale_missed_without_catchup(capsys):
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        g.acquire()
        json.dump({"when": "x", "when_epoch": time.time() - 60 * 3600, "why": "test"},
                  open(g.MISSED, "w", encoding="utf-8"))
        g.release()
        out = capsys.readouterr().out
        assert "CATCHUP" not in out, "a 60h-old missed run is too stale to catch up"
        assert not os.path.exists(g.MISSED)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_overrun_alerts(capsys):
    tmp = tempfile.mkdtemp()
    try:
        g = fresh(tmp)
        g.acquire()
        d = json.load(open(g.LOCK, encoding="utf-8"))
        d["started_epoch"] = time.time() - 26 * 3600
        json.dump(d, open(g.LOCK, "w", encoding="utf-8"))
        g.release()
        assert "OVERRUN" in capsys.readouterr().out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pid_alive():
    import airotate_guard as g
    assert g.pid_alive(os.getpid()) is True
    assert g.pid_alive(999999999) is False
    assert g.pid_alive(None) is False
    assert g.pid_alive(0) is False
