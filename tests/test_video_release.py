"""release_local_video: the cleanup that stops data/videos filling the drive.

It deletes real bytes, so every guard matters -- a false positive loses a video
that has not reached eBay, and a false negative is how D: filled up on 2026-11-27.
"""
import json
import pytest

import ai_amazon_video_to_ebay as V


def _mp4(tmp_path, name="227000000001_B0TEST0001.mp4", size=2048):
    p = tmp_path / name
    p.write_bytes(b"\0" * size)
    return str(p)


def test_releases_after_a_confirmed_2xx_upload(tmp_path):
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": 200}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 2048 and why == ""
    assert not __import__("os").path.exists(f)
    assert state["i1"]["file_released"] is True
    assert state["i1"]["file_released_bytes"] == 2048
    # the path is KEPT so the fetch guard does not re-download
    assert state["i1"]["file"] == f


@pytest.mark.parametrize("st,expect", [
    ({"file": None, "video_id": "v", "upload_http": 200}, "no local file recorded"),
    ({"video_id": "v", "upload_http": 200}, "no local file recorded"),
])
def test_no_file_recorded_is_a_no_op(tmp_path, st, expect):
    freed, why = V.release_local_video({"i1": st}, "i1")
    assert freed == 0 and why == expect


def test_never_deletes_without_a_video_id(tmp_path):
    """No video_id means eBay does not have the bytes -- deleting loses the video."""
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "upload_http": 200}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 0
    assert "no video_id" in why
    assert __import__("os").path.exists(f)


@pytest.mark.parametrize("code", [None, 400, 401, 403, 500, 503, "200", 0, 199, 300])
def test_never_deletes_unless_upload_http_is_2xx(tmp_path, code):
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": code}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 0
    assert "not 2xx" in why
    assert __import__("os").path.exists(f)


@pytest.mark.parametrize("code", [200, 201, 204, 299])
def test_any_2xx_counts_as_uploaded(tmp_path, code):
    f = _mp4(tmp_path, name="ok_%s.mp4" % code)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": code}}
    freed, _why = V.release_local_video(state, "i1")
    assert freed > 0


def test_shared_file_is_kept_when_the_other_entry_has_not_uploaded(tmp_path):
    """21 relisted items shared one .mp4 on 2026-11-27. If the sharer has not
    uploaded, the bytes are still needed."""
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": 200},
             "i2": {"file": f}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 0
    assert "shared with i2" in why
    assert __import__("os").path.exists(f)


def test_shared_file_is_released_when_both_entries_uploaded(tmp_path):
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": 200},
             "i2": {"file": f, "video_id": "v2", "upload_http": 200}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 2048 and why == ""


def test_already_released_is_idempotent(tmp_path):
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": 200}}
    assert V.release_local_video(state, "i1")[0] == 2048
    freed, why = V.release_local_video(state, "i1")
    assert freed == 0 and why == "already released"


def test_missing_file_on_disk_is_marked_released_not_an_error(tmp_path):
    state = {"i1": {"file": str(tmp_path / "gone.mp4"), "video_id": "v1", "upload_http": 200}}
    freed, why = V.release_local_video(state, "i1")
    assert freed == 0 and why == "file already gone"
    assert state["i1"]["file_released"] is True


def test_unknown_item_id_is_a_no_op():
    freed, why = V.release_local_video({}, "nope")
    assert freed == 0 and why == "no local file recorded"


def test_non_dict_sibling_entries_do_not_crash_the_share_check(tmp_path):
    f = _mp4(tmp_path)
    state = {"i1": {"file": f, "video_id": "v1", "upload_http": 200}, "junk": "not-a-dict"}
    freed, _why = V.release_local_video(state, "i1")
    assert freed == 2048
