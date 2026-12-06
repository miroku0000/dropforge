# -*- coding: utf-8 -*-
"""One text-completion entry point for the store's AI steps, with a fallback chain.

WHY (2026-12-06)
    Step 8 rated and rewrote listings through the OpenAI *API*, which bills
    per call against a prepaid balance. On 2026-12-06 that balance hit zero and
    every call returned 429 `credit_balance_exhausted` -- 814 times in one run.
    Nothing alerted: the step logged each failure and carried on, so listings
    went live unrated and unimproved and it only surfaced in a manual log grep.

ORDER (Randy, 2026-12-06): subscription first, local second.
    1. claude      -- `claude -p`, billed to Randy's Claude subscription, not
                      metered API credits. Measured 5.3s/call, exact output.
    2. ollama_ruby -- ruby's Ollama on the tailnet (OLLAMA_HOST). ~0.7s/call.
    3. ollama_mac  -- the MacBook, for when ruby is down.

    Codex was tested and rejected: `codex exec` returns rc=1 and blocks reading
    stdin, and took 15-16s even to fail.

EVERY backend failing is an ALERT, not a log line. That is the specific thing
that went wrong today, so it is the thing this module refuses to do quietly.
"""
import json
import logging
import os
import re
import subprocess
import time

log = logging.getLogger(__name__)

CLAUDE_BIN = os.getenv("CLAUDE_BIN", "claude")
CLAUDE_TIMEOUT = int(os.getenv("LLM_CLAUDE_TIMEOUT", "120"))
OLLAMA_RUBY = os.getenv("OLLAMA_RUBY", "http://100.82.16.65:11434")
OLLAMA_MAC = os.getenv("OLLAMA_MAC", "http://100.99.181.124:11434")
# The two Ollama hosts do NOT carry the same models -- ruby has gemma3:4b,
# the MacBook does not (it has granite4.2:3b / devstral:24b). Asking the
# MacBook for gemma3:4b returns a bare 404 that reads like the host is down.
OLLAMA_MODEL = os.getenv("OLLAMA_STEP8_MODEL", "gemma3:4b")
OLLAMA_MAC_MODEL = os.getenv("OLLAMA_MAC_MODEL", "granite4.2:3b")
OLLAMA_TIMEOUT = int(os.getenv("LLM_OLLAMA_TIMEOUT", "120"))

# Which backend to try first. "claude" per Randy 2026-12-06; set LLM_BACKEND
# to "ollama" to skip the subscription (e.g. for a bulk catch-up run).
PREFERRED = os.getenv("LLM_BACKEND", "claude").lower()

_stats = {"claude": 0, "ollama_ruby": 0, "ollama_mac": 0, "failed": 0}
_alerted = set()


def stats():
    """Per-backend call counts for the run, for the step summary."""
    return dict(_stats)


def reset_stats():
    for k in _stats:
        _stats[k] = 0
    _alerted.clear()


def _alert(key, msg):
    """Loud, once per condition per run. Never swallow."""
    log.error("LLM BACKEND: %s", msg)
    if key in _alerted:
        return
    _alerted.add(key)
    try:
        import notify
        notify.send("Store AI backend problem", msg)
    except Exception as e:                      # alerting must never raise
        log.error("could not push alert (%s): %s", key, str(e)[:120])


def _claude(prompt, timeout=None):
    r = subprocess.run([CLAUDE_BIN, "-p", prompt], capture_output=True, text=True,
                       timeout=timeout or CLAUDE_TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError("claude rc=%s %s" % (r.returncode, (r.stderr or "")[:160]))
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError("claude returned empty output")
    return out


def _ollama(base, prompt, timeout=None, model=None):
    import requests
    r = requests.post(base + "/api/chat", timeout=timeout or OLLAMA_TIMEOUT,
                      json={"model": model or OLLAMA_MODEL, "stream": False,
                            "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    out = ((r.json().get("message") or {}).get("content") or "").strip()
    if not out:
        raise RuntimeError("ollama returned empty output")
    return out


def _chain():
    order = [("claude", lambda p, t: _claude(p, t)),
             ("ollama_ruby", lambda p, t: _ollama(OLLAMA_RUBY, p, t)),
             ("ollama_mac", lambda p, t: _ollama(OLLAMA_MAC, p, t, OLLAMA_MAC_MODEL))]
    if PREFERRED.startswith("ollama"):          # explicit local-only override
        order = order[1:] + order[:1]
    return order


def complete(prompt, timeout=None, what="llm call"):
    """Text completion via the first backend that answers.

    Returns (text, backend_name). Raises RuntimeError only when EVERY backend
    failed -- and alerts before it does.
    """
    errors = []
    for name, fn in _chain():
        try:
            t0 = time.time()
            out = fn(prompt, timeout)
            _stats[name] += 1
            log.debug("%s via %s in %.1fs", what, name, time.time() - t0)
            if name != "claude" and PREFERRED == "claude":
                _alert("fallback_" + name,
                       "subscription path (claude) unavailable -- Step 8 fell back to %s. "
                       "Output still produced, but check the Claude CLI." % name)
            return out, name
        except Exception as e:
            errors.append("%s: %s" % (name, str(e)[:120]))
    _stats["failed"] += 1
    msg = ("ALL LLM backends failed for %s. Tried -> %s. AI listing improvement is "
           "DOWN; listings are going live unrated." % (what, " | ".join(errors)))
    _alert("all_down", msg)
    raise RuntimeError(msg)


def rate(prompt, timeout=None, what="rating"):
    """Completion parsed to an integer 1-10. Returns (rating, backend) or (None, backend)."""
    out, backend = complete(prompt, timeout=timeout, what=what)
    clean = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL)
    m = re.search(r"\b([1-9]|10)\b", clean)
    return (int(m.group(1)) if m else None), backend


def complete_json(system, user, timeout=None, what="json call"):
    """JSON-object completion. Returns (dict, backend); ({}, backend) if unparseable.

    The OpenAI path used response_format={"type":"json_object"}; neither the
    Claude CLI nor Ollama guarantees that, so the instruction goes in the
    prompt and the response is salvaged: strip <think> blocks and ``` fences,
    then take the outermost {...}.
    """
    prompt = ("%s\n\nReturn STRICT JSON only -- no prose, no code fence, no "
              "explanation.\n\n%s" % (system, user))
    out, backend = complete(prompt, timeout=timeout, what=what)
    txt = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL)
    txt = re.sub(r"```(?:json)?", "", txt).strip()
    a, b = txt.find("{"), txt.rfind("}")
    if a < 0 or b <= a:
        log.warning("%s: no JSON object in %s reply (%r)", what, backend, txt[:120])
        return {}, backend
    try:
        return json.loads(txt[a:b + 1]), backend
    except ValueError as e:
        log.warning("%s: bad JSON from %s (%s)", what, backend, str(e)[:90])
        return {}, backend


def health():
    """Probe every backend once. For the check-in and for airotate preflight."""
    out = {}
    for name, fn in _chain():
        t0 = time.time()
        try:
            fn("Reply with the single word: OK", 60)
            out[name] = {"ok": True, "seconds": round(time.time() - t0, 1)}
        except Exception as e:
            out[name] = {"ok": False, "error": str(e)[:140]}
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(health(), indent=2))
