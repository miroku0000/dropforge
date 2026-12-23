"""RF sourcing signals. Review signals never authorize live delisting."""
import html
import re

ACCESSORY = re.compile(
    r"\b(?:cases?|covers?|pouches?|holsters?|protectors?|skins?|shells?|straps?|"
    r"replacement bands?|charging docks?|stands?|holders?|mounts?|ear pads?|"
    r"propellers?|replacement batteries|battery packs?|spare parts?|belt clips?|"
    r"antennas?|lanyards?|cables?|carrying bags?)\s+(?:compatible\s+)?(?:for|fits)\b"
    r"|\b(?:watch|tracker|radio|walkie talkie|drone|remote|key fob|earbuds?|headphones?|"
    r"speaker|controller|rc car|airpods?)\s+(?:protective |silicone |carrying |replacement )?"
    r"(?:cases?|covers?|pouches?|holsters?|shells?|skins?|protectors?|straps?|bands?|"
    r"holders?|ear pads?|propellers?|battery|antennas?|belt clips?|charging docks?)\b"
    r"|\b(?:diffuser refills?|refills? (?:for|only)|replacement ear cushions?|"
    r"no electronics|shell only|case only|cover only|no transmitter)\b", re.I)
STRONG = re.compile(
    r"\b(?:bluetooth|wi[ -]?fi|zigbee|z[ -]?wave|matter over thread|"
    r"connectivity protocol (?:rf|thread)|pair wirelessly|radio frequency remote|"
    r"2[.]4\s*g(?:hz)?|(?:315|433|868|915)\s*mhz|rf (?:remote|transmitter|controller)|"
    r"dect|tws|lte|cellular tracker|wireless (?:carplay|android auto))\b", re.I)
DEVICE = re.compile(
    r"\b(?:smart ?(?:watches|watch|bracelet|band)|(?:fitness|activity) trackers?|"
    r"walkie[ -]?talkies?|(?:two|2)[ -]way radios?|drones?|quadcopters?|"
    r"rc (?:\w+ ){0,3}(?:cars?|vehicles?|trucks?|boats?|planes?|helicopters?|robots?|toys?|buggy)|"
    r"(?:remote|radio) control(?:led)? (?:\w+ ){0,3}(?:cars?|trucks?|toys?|robots?|vehicles?|boats?|planes?|dogs?)|"
    r"(?:trucks?|cars?|robots?|toys?)\b.{0,45}\brc|"
    r"(?:shock|electronic training|remote training) collars?|e[ -]?collars?|"
    r"wireless (?:\w+ ){0,4}(?:weather stations?|thermometers?|sensors?|chimes?|mics?|"
    r"microphones?|keyboards?|mice|mouse|remotes?|switches?|speakers?|earbuds?|"
    r"headphones?|headsets?|earphones?|cameras?|controllers?|doorbells?|fences?|keypads?)|"
    r"(?:chime|headphones?|earbuds?|camera|weather station|sensor|keyboard|mouse|speaker|microphone)"
    r"\b.{0,55}\bwireless|cordless phones?|smart (?:plugs?|outlets?|power strips?|speakers?|locks?)|"
    r"(?:uhf|wireless) (?:karaoke |lapel )?mic(?:rophone)?s?|"
    r"(?:rf|wireless) (?:remote )?control(?:ler)?s?|(?:gps|cellular) trackers?)\b", re.I)
REVIEW = re.compile(
    r"\b(?:carplay|android auto|app[ -]?(?:control\w*|remote)|remote app|"
    r"(?:smart|connected)\b.{0,38}\b(?:lights?|lighting|lamps?|scales?|fans?|diffuser|"
    r"spray|appliances?|heaters?|robots?|cameras?|bulbs?|thermostats?|doorbells?|feeders?|"
    r"clock|fountain|air purifier|vacuum|switches?)|"
    r"(?:fan|fans|lights?|lamps?|bulbs?|scale|heater|camera|outlet|clock)\b.{0,35}\bsmart|"
    r"(?:wall sconces?|(?:flood|solar|camping|outdoor|security|fairy|ground|shed|street|landscape) lights?|fireplace|elliptical|ceiling fan|garage door|robot dog|switch 2|gamepad|"
    r"projector|outlet|dimmer|rgb|led strip|outdoor string lights?)\b.{0,65}\b(?:remote|controller)|"
    r"(?:remote|controller)\b.{0,35}\b(?:fireplace|outlet|dimmer|ceiling fan|led strip)|"
    r"(?:two|2)[ -]way (?:lcd )?(?:replacement )?remote|"
    r"(?:active noise cancelling|anc) headphones?|"
    r"(?:training collar|dog collar)\b.{0,50}\b(?:beep|vibration|rechargeable|remote))\b", re.I)


def normalize(title):
    return " ".join(html.unescape(title or "").lower().replace("\u200b", "")
                    .replace("\u2011", "-").replace("‑", "-").split())


def passive(title):
    t = normalize(title)
    # A device bundled with a case still transmits.
    return bool(ACCESSORY.search(t) and not re.search(
        r"\b(?:with|includes?|plus)\s+(?:a |free |charging |protective |carrying )*(?:case|cover|pouch|transmitter)\b", t))


def nonradio(title):
    t = normalize(title)
    if passive(t):
        return True
    if STRONG.search(t):
        return False
    if re.search(r"\b(?:ir|infrared)[ -]only\b|\b(?:ir|infrared) remote\b", t):
        return True
    if re.search(r"\b(?:gps receiver|gps navigator|gps navigation|gps unit)\b", t) and not re.search(r"\b(?:tracker|wireless|sim|carplay|android auto)\b", t):
        return True
    if re.search(r"\b(?:smart phone|smartphone)\b.*\b(?:toy|games)\b", t) and "wireless" not in t:
        return True
    if "smart garden" in t and "app control" not in t:
        return True
    if re.search(r"\b(?:charging pad|wireless charger)\b", t):
        return True
    return bool(re.search(r"\b(?:ir|infrared)(?:[ -]only)?\s+(?:remote|control)|"
                          r"\b(?:ir|infrared)[ -]only\b|\bwired(?:[ -]only)?\b(?!.*gps tracker)|"
                          r"\b(?:passive gps|gps receiver only|gps speedometer|cellular shades?)\b", t)
                and not re.search(r"\bwireless\b", t))


def signal(title):
    t = normalize(title)
    if nonradio(t):
        return None
    m = STRONG.search(t) or DEVICE.search(t) or REVIEW.search(t)
    return m.group() if m else None
