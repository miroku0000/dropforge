"""video_rollout_check.py: the standalone video task must not fail silently."""
import video_rollout_check as vc

GOOD = """queue 3794 | batch 500 | tiers {1: 21, 2: 479}
=== rollout run 2026-11-21 15:41 ===
  batch requested : 500
  attached                      271
  skipped: no video             180
  control                        49
  queue remaining : 3294
"""


def test_healthy_run_is_silent():
    s = vc.read_summary(GOOD)
    assert s["batch"] == 500 and s["attached"] == 271 and s["queue_remaining"] == 3294
    assert vc.verdict(s, 0) is None


def test_crash_alerts():
    v = vc.verdict(vc.read_summary("Traceback (most recent call last):\nKeyError: 'x'\n"), 1)
    assert v and v[0] == "Video rollout FAILED" and v[2] == "high"


def test_no_summary_alerts_even_with_exit_zero():
    assert vc.verdict(vc.read_summary(""), 0)[0] == "Video rollout FAILED"


def test_attaching_nothing_alerts():
    log = GOOD.replace("  attached                      271\n", "")
    v = vc.verdict(vc.read_summary(log), 0)
    assert v and v[0] == "Video rollout attached NOTHING"


def test_small_or_empty_batch_with_no_attach_is_not_an_alert():
    log = "=== rollout run 2026-12-20 14:00 ===\n  batch requested : 3\n  queue remaining : 0\n"
    assert vc.verdict(vc.read_summary(log), 0) is None


def test_quota_stop_is_reported_at_normal_priority():
    log = GOOD + "  !! stopped early on eBay ReviseFixedPriceItem daily quota\n"
    v = vc.verdict(vc.read_summary(log), 0)
    assert v and "quota" in v[0] and v[2] == "default"
