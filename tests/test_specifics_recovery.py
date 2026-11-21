"""specifics_recovery.py: add the item specifics eBay says are missing (error 21919303)."""
import specifics_recovery as sr

ERR = ("'ReviseFixedPriceItem: Class: RequestError, Severity: Error, Code: 21919303, "
       "The item specific Model\xa0is missing. The item specific Model\xa0is missing.\xa0Add Model "
       "to this listing, enter a valid value, and then try again.\n"
       "Class: RequestError, Severity: Error, Code: 21919303, The item specific Connectivity\xa0is "
       "missing. The item specific Connectivity\xa0is missing.\xa0Add Connectivity to this listing")


def test_missing_names_from_the_ebay_error():
    assert sr.missing_names(ERR) == ["Model", "Connectivity"]
    assert sr.missing_names("The item specific Item Length is missing.") == ["Item Length"]
    assert sr.missing_names(r"The item specific Type\xa0is missing.") == ["Type"]   # repr()'d text
    assert sr.missing_names("Code: 10007, System error.") == []


def test_only_model_and_mpn_fall_back_to_does_not_apply():
    got = sr.choose_values(["Model", "MPN", "Color", "Type"], {"Type": "USB-C Cable"})
    assert got == {"Model": "Does Not Apply", "MPN": "Does Not Apply", "Type": "USB-C Cable"}


def test_junk_answers_are_not_values():
    got = sr.choose_values(["Model", "Color", "Type"], {"Model": "0", "Color": "N/A", "Type": " Unknown "})
    assert got == {"Model": "Does Not Apply"}


def test_values_are_cut_to_ebays_length_limit():
    assert len(sr.choose_values(["Type"], {"Type": "x" * 200})["Type"]) == sr.MAX_VALUE_LEN


class FakeEbay:
    """Stands in for GetItem / ReviseFixedPriceItem."""

    def __init__(self, specs, replies):
        self.specs, self.replies, self.sent = specs, list(replies), []

    def get_listing(self, item_id, token):
        return {k: list(v) for k, v in self.specs.items()}, "Acme USB-C Cable 6ft Black", "desc"

    def revise_specifics(self, item_id, specs, token):
        self.sent.append(specs)
        ack, msgs = self.replies.pop(0)
        if ack == "Success":
            self.specs = specs
        return ack, msgs


def _patch(monkeypatch, fake, tmp_path):
    monkeypatch.setattr(sr, "get_listing", fake.get_listing)
    monkeypatch.setattr(sr, "revise_specifics", fake.revise_specifics)
    monkeypatch.setattr(sr, "LOG_FILE", str(tmp_path / "log.jsonl"))


def test_recover_adds_values_and_keeps_existing_specifics(monkeypatch, tmp_path):
    fake = FakeEbay({"Brand": ["Acme"], "Features": ["Fast", "Braided"]}, [("Success", [])])
    _patch(monkeypatch, fake, tmp_path)
    ok = sr.recover("1", ERR, token="t", infer=lambda title, names, desc: {"Connectivity": "USB-C"})
    assert ok is True
    sent = fake.sent[0]
    # A revise REPLACES the whole set: Brand and both Features values must go back too.
    assert sent["Brand"] == ["Acme"] and sent["Features"] == ["Fast", "Braided"]
    assert sent["Connectivity"] == ["USB-C"] and sent["Model"] == ["Does Not Apply"]
    assert '"ok": true' in (tmp_path / "log.jsonl").read_text()


def test_recover_does_not_guess_and_leaves_the_listing_alone(monkeypatch, tmp_path):
    fake = FakeEbay({"Brand": ["Acme"]}, [])
    _patch(monkeypatch, fake, tmp_path)
    ok = sr.recover("1", ERR, token="t", infer=lambda title, names, desc: {})
    assert ok is False and fake.sent == []          # Connectivity unknown -> nothing is sent


def test_recover_follows_up_when_ebay_names_more(monkeypatch, tmp_path):
    fake = FakeEbay({"Brand": ["Acme"]}, [
        ("Failure", ["The item specific Type is missing. Add Type to this listing"]),
        ("Success", [])])
    _patch(monkeypatch, fake, tmp_path)
    ok = sr.recover("1", ERR, token="t", infer=lambda title, names, desc: {
        "Connectivity": "USB-C", "Type": "Cable"})
    assert ok is True and fake.sent[-1]["Type"] == ["Cable"]


def test_recover_gives_up_on_an_unrelated_rejection(monkeypatch, tmp_path):
    fake = FakeEbay({"Brand": ["Acme"]}, [("Failure", ["You are not allowed to revise ended listings."])])
    _patch(monkeypatch, fake, tmp_path)
    assert sr.recover("1", ERR, token="t", infer=lambda t, n, d: {"Connectivity": "USB-C"}) is False
    assert len(fake.sent) == 1


def test_recover_never_raises(monkeypatch, tmp_path):
    def boom(item_id, token):
        raise RuntimeError("network down")
    monkeypatch.setattr(sr, "get_listing", boom)
    assert sr.recover("1", ERR, token="t", infer=lambda t, n, d: {}) is False
    assert sr.recover("1", "Code: 10007, System error.", token="t") is False


def test_specifics_xml_escapes_and_limits(monkeypatch):
    captured = {}
    monkeypatch.setattr(sr, "_call", lambda name, body, token: captured.update(body=body) or "<Ack>Success</Ack>")
    specs = {"Brand": ["A&B <Co>"]}
    specs.update({"N%d" % i: ["v"] for i in range(60)})
    ack, _ = sr.revise_specifics("1", specs, "t")
    assert ack == "Success"
    assert "A&amp;B &lt;Co&gt;" in captured["body"]
    assert captured["body"].count("<NameValueList>") == sr.MAX_SPECIFICS
