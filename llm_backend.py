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
    2. codex       -- OpenAI Codex CLI with its own login.
    3. ollama_ruby -- ruby's Ollama on the tailnet (OLLAMA_HOST). ~0.7s/call.
    4. ollama_mac  -- the MacBook, for when ruby is down.

EVERY backend failing is an ALERT, not a log line. That is the specific thing
that went wrong today, so it is the thing this module refuses to do quietly.
"""
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

CLAUDE_BIN = os.getenv("CLAUDE_BIN", "claude")
CLAUDE_TIMEOUT = int(os.getenv("LLM_CLAUDE_TIMEOUT", "120"))
# Sonnet is ample for item-specifics and rating work and has its own quota.
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "sonnet")
CODEX_BIN = os.getenv("CODEX_BIN", "codex")
CODEX_TIMEOUT = int(os.getenv("LLM_CODEX_TIMEOUT", "120"))
OLLAMA_RUBY = os.getenv("OLLAMA_RUBY", "http://100.82.16.65:11434")
OLLAMA_MAC = os.getenv("OLLAMA_MAC", "http://100.99.181.124:11434")
# The two Ollama hosts do NOT carry the same models -- ruby has gemma3:4b,
# the MacBook does not (it has granite4.2:3b / devstral:24b). Asking the
# MacBook for gemma3:4b returns a bare 404 that reads like the host is down.
OLLAMA_MODEL = os.getenv("OLLAMA_STEP8_MODEL", "gemma3:4b")
OLLAMA_MAC_MODEL = os.getenv("OLLAMA_MAC_MODEL", "granite4.2:3b")
OLLAMA_TIMEOUT = int(os.getenv("LLM_OLLAMA_TIMEOUT", "120"))

# Which backend to try first. "claude" per Randy 2026-12-06; set LLM_BACKEND
# to "ollama" to try the local models first (e.g. for a bulk catch-up run).
PREFERRED = os.getenv("LLM_BACKEND", "claude").lower()

_stats = {"claude": 0, "codex": 0, "ollama_ruby": 0, "ollama_mac": 0, "failed": 0}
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
    # Pin the model. The CLI default is whatever the account's current default
    # is, and on 2026-12-08 that was Fable -- whose own weekly limit was spent,
    # so every Step 8 call fell through to Ollama (365 alerts in one day) while
    # sonnet/haiku/opus on the SAME subscription answered fine. Naming the model
    # keeps Step 8 off a quota we do not control the default of.
    cmd = [CLAUDE_BIN, "-p"]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    # Close stdin explicitly. Inheriting the parent's makes the CLI wait 3s for
    # piped input on EVERY call before proceeding -- pure latency across the
    # hundreds of Step 8 calls an airotate run makes.
    r = subprocess.run(cmd + [prompt], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL,
                       timeout=timeout or CLAUDE_TIMEOUT)
    if r.returncode != 0:
        # Include stdout, not just stderr: the CLI prints quota messages
        # ("You've hit your <model> limit - resets ...") on STDOUT, so a
        # stderr-only error reads as a bare "rc=1" and hides the real cause.
        detail = ((r.stderr or "").strip() or (r.stdout or "").strip())[:200]
        raise RuntimeError("claude rc=%s %s" % (r.returncode, detail))
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError("claude returned empty output")
    return out


def _codex(prompt, timeout=None):
    env = os.environ.copy()
    env.pop("OPENAI_API_KEY", None)
    env.pop("CODEX_API_KEY", None)
    with tempfile.TemporaryDirectory(prefix="listing-codex-") as workdir:
        answer = Path(workdir) / "answer.txt"
        cmd = [CODEX_BIN, "exec", "--ignore-user-config", "--ephemeral",
               "--skip-git-repo-check", "--sandbox", "read-only",
               "-c", 'approval_policy="never"', "--output-last-message", str(answer), "-"]
        result = subprocess.run(
            cmd, cwd=workdir, env=env, capture_output=True, encoding="utf-8",
            input="Complete the text request below using only the supplied information. "
                  "Do not use tools or access files. Return only the requested output.\n\n" + prompt,
            timeout=timeout or CODEX_TIMEOUT,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise RuntimeError("codex rc=%s %s" % (result.returncode, detail[-1][:160] if detail else ""))
        out = answer.read_text(encoding="utf-8").strip() if answer.is_file() else ""
        if not out:
            raise RuntimeError("codex returned empty output")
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
             ("codex", lambda p, t: _codex(p, t)),
             ("ollama_ruby", lambda p, t: _ollama(OLLAMA_RUBY, p, t)),
             ("ollama_mac", lambda p, t: _ollama(OLLAMA_MAC, p, t, OLLAMA_MAC_MODEL))]
    if PREFERRED.startswith("ollama"):
        order = order[2:] + order[:2]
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
                # Name the actual failure. Reporting only "unavailable" cost a
                # day of Step 8 running on the fallback while the cause (a spent
                # quota on the CLI's default model) sat unlogged.
                _alert("fallback_" + name,
                       "subscription path (claude) unavailable -- Step 8 fell back to %s. "
                       "Output still produced, but check the Claude CLI. Cause -> %s"
                       % (name, "; ".join(errors) or "unknown"))
            return out, name
        except Exception as e:
            detail = "%s: %s" % (name, str(e)[:200])
            errors.append(detail)
            # Log every fallback at WARNING, not just a total outage: a backend
            # that quietly stops answering is exactly what needs to be visible.
            log.warning("LLM backend %s failed for %s -- trying the next one. %s",
                        name, what, detail)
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
