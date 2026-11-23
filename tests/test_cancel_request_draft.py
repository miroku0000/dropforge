"""cancel_request_draft: a draft only for long-failing out-of-stock orders, written once."""
import os

import cancel_request_draft as cd

REC = {"id": "PY1", "buyer": "buyer1", "ebay_order": "10-12345-67890",
       "reason": "product_unavailable", "age_h": 50.0, "title": "Blue Widget 4-Pack"}


def test_due_only_when_out_of_stock_and_old_enough():
    assert cd.due(REC)
    assert not cd.due(dict(REC, age_h=cd.DRAFT_AFTER_HOURS - 1))
    assert not cd.due(dict(REC, reason="insufficient_zma_balance"))
    assert not cd.due(dict(REC, reason="item_not_supported"))
    assert not cd.due(dict(REC, ebay_order=""))


def test_draft_is_written_once_and_never_overwritten(tmp_path):
    out = str(tmp_path / "drafts")
    p = cd.write(REC, out)
    assert p and os.path.exists(p)
    text = open(p, encoding="utf-8").read()
    assert "NOT SENT" in text and "Blue Widget 4-Pack" in text and "10-12345-67890" in text
    assert "Cancel this order" in text
    open(p, "w", encoding="utf-8").write("edited by hand")
    assert cd.write(REC, out) is None
    assert open(p, encoding="utf-8").read() == "edited by hand"


def test_message_without_a_title_still_reads():
    assert "Thank you for your order." in cd.message("")


def test_order_id_cannot_escape_the_folder(tmp_path):
    p = cd.path_for("..\..\evil", str(tmp_path))
    assert os.path.dirname(p) == str(tmp_path)
