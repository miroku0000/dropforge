"""
Lightweight push notifications + local log for the automation pipeline.

Channels are all optional -- with none configured it just logs locally, so
nothing breaks. Configure any of these in notify_config.txt (key=value lines):

    ntfy_topic=my-secret-ebay-topic       # install the ntfy app, subscribe to
                                           # this topic -> instant phone push,
                                           # no account. (or set env NTFY_TOPIC)
    ntfy_server=https://ntfy.sh           # optional, this is the default
    telegram_token=123:ABC                # optional Telegram bot
    telegram_chat_id=987654321
    email_to=you@example.com              # optional; defaults to GMAIL_ADDRESS.
                                          # Email is the automatic LAST-RESORT
                                          # fallback when ntfy/Telegram fail or
                                          # are quota-exhausted -- it reuses the
                                          # Gmail creds already in config.py.

Usage:
    from notify import send
    send("airotate done", "33 ok, 2 warnings", priority="default", tags="package")
"""

import os
import logging
from datetime import datetime

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler("ebay_ads_automation.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

CONFIG_FILE = "notify_config.txt"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
# Alerts that no push channel accepted (e.g. ntfy 429 "daily quota reached")
# are queued here and prepended to the next successful push, so a failure
# digest can't silently vanish.
UNDELIVERED_FILE = os.path.join("logs", "undelivered_notifications.txt")


def _config():
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    return cfg


def send(title, message, priority="default", tags=None):
    """Push `message` to every configured channel; always logs locally.
    Returns True if at least one push channel accepted it."""
    cfg = _config()
    sent = False
    backlog = _read_backlog()
    if backlog:
        message = ((message or "") + "\n\n--- " + f"{len(backlog)} earlier alert(s) were NOT delivered:\n"
                   + "\n".join(backlog))

    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic")
    if topic:
        server = cfg.get("ntfy_server", DEFAULT_NTFY_SERVER).rstrip("/")
        url = topic if topic.startswith("http") else f"{server}/{topic}"
        headers = {"Title": _ascii(title), "Priority": priority}
        if tags:
            headers["Tags"] = tags
        try:
            r = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
            if r.status_code < 300:
                sent = True
            else:
                log.warning(f"ntfy returned {r.status_code}: {r.text[:120]}")
        except Exception as e:
            log.warning(f"ntfy push failed: {e}")

    tok, chat = cfg.get("telegram_token"), cfg.get("telegram_chat_id")
    if tok and chat:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                json={"chat_id": chat, "text": f"*{title}*\n{message}", "parse_mode": "Markdown"},
                timeout=15,
            )
            if r.status_code < 300:
                sent = True
            else:
                # Used to be silent: a wrong token/chat_id looked identical to
                # "telegram not configured", which hid the misconfiguration.
                log.warning(f"telegram returned {r.status_code}: {r.text[:120]}")
        except Exception as e:
            log.warning(f"telegram push failed: {e}")

    # Last-resort EMAIL fallback. ntfy's free tier enforces a daily message quota and
    # silently 429s once it is hit (observed 2026-09-26/27: 5 rejections in a morning and
    # a 12-alert backlog rotting in logs/undelivered_notifications.txt). Gmail creds are
    # already configured for the returns flow, so this needs no new secret and makes
    # "critical alert vanished" impossible.
    if not sent:
        if _send_email(title, message):
            sent = True

    first = (message or "").splitlines()[0] if message else ""
    log.info(f"[NOTIFY] {title} :: {first}")
    if sent:
        _clear_backlog()
    else:
        log.info("(no push channel delivered; set ntfy_topic in notify_config.txt to get phone push)")
        if topic or (tok and chat):     # a channel IS configured but rejected it
            _queue_undelivered(title, first)
    return sent


def _send_email(title, message):
    """Email the alert to ourselves via Gmail. Returns True if it went out.

    Deliberately the LAST channel tried: it is slower and noisier than push, but it has
    no quota worth worrying about, so it is the right floor under ntfy/Telegram.
    """
    try:
        import config
        addr = getattr(config, "GMAIL_ADDRESS", "") or ""
        pw = getattr(config, "GMAIL_APP_PASSWORD", "") or ""
    except Exception:
        return False
    cfg = _config()
    to = cfg.get("email_to") or addr
    if not addr or not pw or not to:
        return False
    try:
        import ssl
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["From"] = addr
        msg["To"] = to
        msg["Subject"] = f"[eBay alert] {title}"[:200]
        msg.set_content(message or title)
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=40) as s:
            s.login(addr, pw.replace(" ", ""))
            s.send_message(msg)
        log.info("alert emailed to %s (push channels unavailable)", to)
        return True
    except Exception as e:
        log.warning(f"email fallback failed: {e}")
        return False


def _read_backlog():
    try:
        with open(UNDELIVERED_FILE, "r", encoding="utf-8") as f:
            return [l.rstrip("\n") for l in f if l.strip()][-10:]
    except OSError:
        return []


def _queue_undelivered(title, first):
    try:
        os.makedirs(os.path.dirname(UNDELIVERED_FILE), exist_ok=True)
        with open(UNDELIVERED_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%m-%d %H:%M} {title} :: {first}"[:200] + "\n")
    except OSError as e:
        log.warning(f"could not queue undelivered alert: {e}")


def _clear_backlog():
    try:
        os.remove(UNDELIVERED_FILE)
    except OSError:
        pass


def _ascii(s):
    """ntfy headers must be latin-1 safe; strip non-ascii from the title."""
    return (s or "").encode("ascii", "ignore").decode("ascii") or "notification"


def channel_status():
    """Probe every channel and report health, without sending an alert.

    Exists because a silently single-channel setup is the dangerous state: ntfy
    is a free tier with a daily quota that 429s once hit (seen 2026-09-26/27),
    and the email "floor" under it only exists while the Gmail app password is
    valid. Both failures are invisible until the alert that mattered vanishes.

    Returns [(channel, configured, ok, detail)].
    """
    cfg = _config()
    out = []

    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy_topic")
    if not topic:
        out.append(("ntfy", False, False, "no ntfy_topic set"))
    else:
        server = cfg.get("ntfy_server", DEFAULT_NTFY_SERVER).rstrip("/")
        url = topic if topic.startswith("http") else f"{server}/{topic}"
        try:
            r = requests.post(url, data=b"channel self-test",
                              headers={"Title": "notify self-test", "Priority": "min"}, timeout=15)
            out.append(("ntfy", True, r.status_code < 300,
                        "HTTP %s%s" % (r.status_code,
                                       " (quota exhausted)" if r.status_code == 429 else "")))
        except Exception as e:
            out.append(("ntfy", True, False, str(e)[:80]))

    tok, chat = cfg.get("telegram_token"), cfg.get("telegram_chat_id")
    if not (tok and chat):
        out.append(("telegram", False, False, "no telegram_token/telegram_chat_id set"))
    else:
        try:
            r = requests.get(f"https://api.telegram.org/bot{tok}/getMe", timeout=15)
            out.append(("telegram", True, r.status_code < 300, f"getMe HTTP {r.status_code}"))
        except Exception as e:
            out.append(("telegram", True, False, str(e)[:80]))

    try:
        import config as _c
        addr = getattr(_c, "GMAIL_ADDRESS", "") or ""
        pw = getattr(_c, "GMAIL_APP_PASSWORD", "") or ""
    except Exception:
        addr = pw = ""
    if not (addr and pw):
        out.append(("email", False, False, "GMAIL_ADDRESS/GMAIL_APP_PASSWORD not set"))
    else:
        try:
            import ssl as _ssl, smtplib as _smtp
            sv = _smtp.SMTP_SSL("smtp.gmail.com", 465, timeout=30,
                                context=_ssl.create_default_context())
            sv.login(addr, pw.replace(" ", ""))
            sv.quit()
            out.append(("email", True, True, "SMTP login OK"))
        except Exception as e:
            out.append(("email", True, False, f"{type(e).__name__}: {str(e)[:70]}"))
    return out


def _selftest():
    rows = channel_status()
    print("notification channel health")
    print("-" * 64)
    for name, configured, ok, detail in rows:
        mark = "OK  " if ok else ("FAIL" if configured else "--  ")
        print(f"  [{mark}] {name:9s} {detail}")
    healthy = [r[0] for r in rows if r[2]]
    print("-" * 64)
    print(f"{len(healthy)} of {len(rows)} channel(s) healthy: {', '.join(healthy) or 'NONE'}")
    if not healthy:
        print("CRITICAL: no channel can deliver. Every alert is going nowhere.")
        return 2
    if len(healthy) < 2:
        print("WARNING: single point of failure -- if this channel dies, alerts vanish silently.")
        print("         Add a Telegram bot (telegram_token / telegram_chat_id in "
              + CONFIG_FILE + ") or fix the Gmail app password.")
        return 1
    return 0


def _setup_telegram(token):
    """One-step Telegram setup: check the token, find the chat id from the
    message you sent the bot, write both to notify_config.txt, send a test.

    Before running: in Telegram, message @BotFather -> /newbot -> copy the
    token; then open your new bot and send it any message (a bot cannot write
    to you until you have written to it)."""
    api = f"https://api.telegram.org/bot{token}"
    try:
        me = requests.get(api + "/getMe", timeout=15).json()
    except Exception as e:
        print("could not reach Telegram:", e)
        return 2
    if not me.get("ok"):
        print("Telegram rejected that token:", me.get("description"))
        return 2
    bot = me["result"].get("username")
    upd = requests.get(api + "/getUpdates", timeout=15).json().get("result") or []
    chats = [(u.get("message") or u.get("edited_message") or {}).get("chat") for u in upd]
    chats = [c for c in chats if c and c.get("type") == "private"]
    if not chats:
        print(f"Token OK (bot @{bot}), but nobody has messaged it yet.")
        print(f"Open https://t.me/{bot}, press Start (or send any message), then rerun this.")
        return 1
    chat = chats[-1]
    keep = []
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            keep = [ln.rstrip("\n") for ln in f
                    if not ln.strip().startswith(("telegram_token=", "telegram_chat_id="))]
    keep += [f"telegram_token={token}", f"telegram_chat_id={chat['id']}"]
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(keep) + "\n")
    r = requests.post(api + "/sendMessage", timeout=15,
                      data={"chat_id": chat["id"],
                            "text": "eBay store alerts are now connected to this chat."})
    print(f"Saved to {CONFIG_FILE}: bot @{bot} -> chat with {chat.get('first_name') or chat['id']}. "
          f"Test message HTTP {r.status_code}.")
    return 0 if r.status_code < 300 else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    if "--setup-telegram" in sys.argv:
        i = sys.argv.index("--setup-telegram")
        if len(sys.argv) <= i + 1:
            print("usage: python notify.py --setup-telegram <bot token from @BotFather>")
            sys.exit(2)
        sys.exit(_setup_telegram(sys.argv[i + 1]))
    t = sys.argv[1] if len(sys.argv) > 1 else "test"
    m = sys.argv[2] if len(sys.argv) > 2 else "notify.py test message"
    print("delivered to a push channel:" , send(t, m))
