import ai_ebay_issue_resolution_to_blacklist as irc


def test_rows_from_issues_json_reads_every_group_once():
    data = {"listingNotificationsV2": [
        {"violationGroup": "ON_HOLD_NON_FIXABLE", "listingNotifications": [
            {"listingId": "227627878832", "title": "Soap", "violationDetailsV2": [{"policyName": "policy"}]}]},
        {"violationGroup": "ON_HOLD_FIXABLE", "listingNotifications": [
            {"listingId": "227627928773", "title": "Mic", "violationDetailsV2": [{"policyName": "Electronic equipment policy"}]},
            {"listingId": "227627878832", "title": "dup", "violationDetailsV2": []},
            {"listingId": "bad", "title": "x"}]},
        {"violationGroup": "ENDED", "listingNotifications": [{"listingId": "227515475504", "title": "Old"}]}]}
    rows = irc.rows_from_issues_json(data)
    assert [(r["itemid"], r["group"]) for r in rows] == [("227627878832", "not allowed"), ("227627928773", "revisable"),
                                                         ("227515475504", "ended")]
    assert rows[1]["policy"] == "Electronic equipment policy"
    assert irc.rows_from_issues_json({}) == [] and irc.rows_from_issues_json(None) == []
