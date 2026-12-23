"""Source evidence and final publication policy for the store's PriceYak routes."""
import datetime
import json
import re
from pathlib import Path

import title_gate
import fcc_scope
import logging
log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
GATE_LOG = DATA_DIR / "fcc_gate_log.jsonl"
SECTIONS = ("#feature-bullets,#productOverview_feature_div,#productDescription,"
            "#productDetails_techSpec_section_1,#productDetails_detailBullets_sections1,"
            "#prodDetails,#productDetails_feature_div,#detailBullets_feature_div,#technicalSpecifications_section_1,#legalDisclaimer_feature_div")


def _guard():
    import ai_ebay_fcc_guard
    return ai_ebay_fcc_guard


def in_scope(title):
    return (title_gate.why(title) or "").startswith(("rf:", "radio:"))


def _log(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(row, ts=datetime.datetime.now().astimezone().isoformat())) + "\n")


def source(asin, page):
    """Bind to the selected child ASIN. Never use parent URLs or recommendations."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page, "lxml")
    title = soup.select_one("#productTitle")
    selected = {str(x.get("value", "")).strip().upper()
                for x in soup.select('input[name="ASIN"],input#ASIN') if x.get("value")}
    if (not re.fullmatch("[A-Z0-9]{10}", asin) or selected != {asin} or not title
            or not title.get_text(strip=True) or soup.select_one("#captchacharacters,form[action*='validateCaptcha']")):
        raise ValueError("unverified ASIN or variant")
    for tag in soup.select("script,style,noscript,template,[hidden],.aok-hidden,#customerReviews,#sims-consolidated-1_feature_div"):
        tag.decompose()
    sections = [x.get_text(" ", strip=True) for x in soup.select(SECTIONS)
                if not x.find_parent(id="sims-consolidated-1_feature_div")]
    specs = "\n".join(filter(None, sections))
    if not specs:
        raise ValueError("missing product details")
    return title.get_text(" ", strip=True), specs


def evidence(asin, page, model=None):
    return _evidence(*source(asin, page), model)


def _evidence(title, specs, model):
    models = set(re.findall(r"(?i)\b(?:item model number|model number)\s*[:#]?\s*([a-z0-9][\w.-]*)", specs))
    models = {m.rstrip(".").lower() for m in models}
    if len(models) > 1 or (model and model.casefold() not in {m.casefold() for m in models}):
        return None, "unverified model"
    value, why = _guard().find_fcc_id(specs)
    if value and (not models or not all(re.search(r"\d", m) and m not in {"000", "0"} for m in models)):
        return None, "unverified model"
    return value, why


def _fetch(asin, token):
    if not token:
        import alt_source
        token = alt_source.crawlbase_token()
    for attempt in range(2):
        page, err = _guard().amazon_page(asin, token)
        if page and not err:
            return page
    raise ValueError("source unavailable after retry")


def source_signal(specs):
    """Only inspect product sections. Related products and ads are out of scope."""
    match = fcc_scope.STRONG.search(specs)
    return match.group() if match else None


def check(asin, title, cb_token=None, fetch=None, *, stage="scrape", retailer="amazon",
          model=None, log_path=None, specific=None, product_page=None):
    """A source pass is not permission to send an ASIN-only publication request."""
    asin = str(asin).strip().upper()
    title = (title or "").strip()
    def finish(action, why, value=None):
        _log(log_path or GATE_LOG, dict(asin=asin, title=title, stage=stage, retailer=retailer,
                                       decision=action, allow=action == "pass", reason=why, fcc_id=value))
        return action == "pass", why

    if stage not in {"scrape", "publish", "retry", "review"}:
        return finish("hold", "unverified: invalid stage")
    page = product_page
    try:
        missing_title = title.lower() in ("", "n/a", "none", "unknown")
        if missing_title or page is not None:
            if retailer != "amazon":
                return finish("hold", "unverified: missing title")
            if page is None:
                page = fetch(asin) if fetch else _fetch(asin, cb_token)
            actual, details = source(asin, page)
            if missing_title or not title_gate.why(title):
                title = actual
            signal = source_signal(details)
            if signal and not title_gate.why(title) and not fcc_scope.passive(title):
                title = title + " " + signal
        why = title_gate.why(title)
        if not why:
            return finish("pass", "not RF")
        if why.startswith("hold:") or "scope unavailable" in why:
            return finish("hold", why)
        if not why.startswith("rf:"):
            return finish("reject", why)
        if retailer != "amazon":
            return finish("hold", "unverified: no exact Amazon mapping")
        if page is None:
            page = fetch(asin) if fetch else _fetch(asin, cb_token)
        actual, details = source(asin, page)
        actual_rule = title_gate.why(actual)
        if actual_rule and (actual_rule.startswith("hold:") or "scope unavailable" in actual_rule):
            return finish("hold", actual_rule)
        if actual_rule and not actual_rule.startswith("rf:"):
            return finish("reject", actual_rule)
        if (fcc_scope.nonradio(actual) and not fcc_scope.STRONG.search(details)
                and not re.search(r"(?i)\b(?:infrared|IR)[ -](?:remote|control)", actual)):
            return finish("hold", "unverified: source/title conflict")
        if re.search(r"(?i)\b(?:infrared|IR)[ -](?:remote|control)|remote (?:control )?uses infrared", actual + " " + details) and not fcc_scope.STRONG.search(title + " " + actual + " " + details):
            return finish("pass", "source confirms infrared remote")
        value, note = _evidence(actual, details, model)
        if not value:
            if note.startswith(("unverified", "conflicting")):
                return finish("hold", note)
            if (fcc_scope.REVIEW.search(fcc_scope.normalize(title))
                    and not (fcc_scope.STRONG.search(actual + " " + details)
                             or fcc_scope.DEVICE.search(actual)
                             or re.search(r"(?i)\b(?:pair wirelessly|radio frequency|wireless connection)\b", details))):
                return finish("hold", "unverified: ambiguous RF capability, no FCC ID")
            return finish("reject", "RF device, no FCC ID on source page")
        if stage == "publish" and specific != value:
            return finish("hold", "cannot populate FCC ID before publication", value)
        return finish("pass", "FCC ID " + value, value)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        return finish("hold", "unverified: " + type(exc).__name__)


def ready(ids, titles=None, retailer="amazon", stage="publish"):
    """All current create_batch adapters send IDs only, never a verified specific."""
    return [a for a in ids if check(a, (titles or {}).get(a), stage=stage, retailer=retailer)[0]]


def split(candidates, cb_token=None, fetch=None, log_path=None):
    ok, bad = {}, {}
    for asin, title in (candidates or {}).items():
        allow, reason = check(asin, title, cb_token, fetch, log_path=log_path)
        if allow:
            ok[asin] = title
        else:
            bad[asin] = reason
    return ok, bad


def remember_rejects(asins):
    """Add rejected ASINs to the prefilter's known_reject ledger."""
    if not asins:
        return []
    try:
        return _guard().add_known_reject(list(asins))
    except Exception as e:
        log.warning("fcc_gate: known_reject update failed (%s)", str(e)[:100])
        return []
