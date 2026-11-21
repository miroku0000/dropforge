"""airotate_report.py: the run digest must only say FAILED when a step really failed."""
import airotate_report as ar

OWN_WARNING = "[WARNING] OpenAI optimization had issues"       # echoed by airotate.bat itself


def _digest(tmp_path, text):
    p = tmp_path / "airotate_test.log"
    p.write_text(text, encoding="utf-8")
    steps, metrics, times = ar.parse(str(p))
    return steps, ar.build_digest(steps, metrics, times)


TRACEBACK = """Traceback (most recent call last):
  File "D:\\zikprocessor\\src\\ebay_utils.py", line 2235, in update_item_specifics
    response = api.execute(call_name, request)
ebaysdk.exception.ConnectionError: 'ReviseFixedPriceItem: Class: RequestError, Code: 10007'
"""


def test_the_bat_files_own_warnings_are_known():
    own = ar._bat_warnings()
    assert "openai optimization had issues" in own
    assert "alerting is degraded - see the channel table above" in own


def test_caught_traceback_is_not_a_failure(tmp_path):
    steps, (title, body, prio, summary) = _digest(tmp_path, (
        "[STEP 8] Optimizing listings with OpenAI (min ratings: 8)...\n" + TRACEBACK +
        "[FAILURE] Update failed or encountered errors for ItemID 1\nProcessing Complete!\n"
        "[STEP 10] Generating listing ratings report...\n"))
    assert title == "airotate: all clear" and prio == "low"
    assert summary["failed"] == 0 and summary["issues"] == 0
    assert summary["handled_errors"] == {"8": 1}
    assert "handled errors" in body and "[8] x1" in body


def test_traceback_followed_by_nonzero_exit_is_a_failure(tmp_path):
    _, (title, body, prio, summary) = _digest(tmp_path, (
        "[STEP 8] Optimizing listings with OpenAI (min ratings: 8)...\n" + TRACEBACK +
        OWN_WARNING + "\n[STEP 10] Generating listing ratings report...\n"))
    assert summary["failed"] == 1 and prio == "high"
    assert "X [8] ebaysdk.exception.ConnectionError" in body


def test_script_retry_warnings_are_not_step_warnings(tmp_path):
    _, (title, _, prio, summary) = _digest(tmp_path, (
        "[STEP 8] Optimizing listings with OpenAI (min ratings: 8)...\n"
        "[WARNING] Exception on attempt 1: 'ReviseFixedPriceItem: Code: 21919303', retrying...\n"
        "[WARNING] Description update failed on attempt 2: 'ReviseFixedPriceItem'\n" + TRACEBACK +
        "[WARNING] Exception on attempt 2: 'ReviseFixedPriceItem', retrying...\n"
        "Processing Complete!\n"))
    assert title == "airotate: all clear" and prio == "low"
    assert summary["handled_errors"] == {"8": 4}


def test_nonzero_exit_without_traceback_is_a_warning(tmp_path):
    _, (title, _, prio, summary) = _digest(tmp_path, (
        "[STEP 8] Optimizing listings with OpenAI (min ratings: 8)...\n" + OWN_WARNING + "\n"))
    assert title == "airotate: 1 warning(s)" and prio == "default"
    assert summary["failed"] == 0


def test_critical_step_crash_is_urgent(tmp_path):
    _, (title, body, prio, _) = _digest(tmp_path, (
        "[STEP 14] Sending offers to eligible buyers (5% off)...\n"
        "Traceback (most recent call last):\n"
        "RuntimeError: CDP port 19222 is held by a Chrome window\n"
        "[WARNING] Send offers had issues\n"))
    assert prio == "urgent" and title.startswith("airotate CRITICAL: step 14 crashed")
    assert "!!! STEP 14 CRASHED" in body


def test_empty_log_is_urgent(tmp_path):
    _, (title, _, prio, _) = _digest(tmp_path, "")
    assert title == "airotate: NO OUTPUT" and prio == "urgent"


def test_utf16_run_log_is_readable(tmp_path):
    p = tmp_path / "airotate_utf16.log"
    p.write_bytes("[STEP 0] Refreshing OAuth token...\n".encode("utf-16"))
    steps, _, _ = ar.parse(str(p))
    assert [s["id"] for s in steps] == ["0"]
