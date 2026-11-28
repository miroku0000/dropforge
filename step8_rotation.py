# -*- coding: utf-8 -*-
"""Rotating per-run slice for the Step 8 listing optimizer.

WHY (2026-11-28)
----------------
Step 8 fetched a description for EVERY active listing on every run. On
2026-11-27 that was 5,689 GetItem calls in one step, which spent the whole
daily allowance and left Step 6d (the off-eBay policy gate), Step 10 and the
pending catalogue sweep with nothing -- on a week when two listings were hidden
for exactly the content that gate exists to strip.

So the optimizer now takes a slice per run and rotates through the catalogue
over several days. Coverage is unchanged across a cycle; the daily call cost is
bounded.

ROTATION IS BY ITEM ID, NOT BY OFFSET
-------------------------------------
An offset cursor silently skips listings when the catalogue changes size between
runs -- and it changes every day here (listings are created and culled by the
hundreds). Instead the state file records which ItemIDs have been done in the
current cycle, so the next slice is "the first N listings not yet done". When
nothing is left undone the cycle resets. A listing that disappears mid-cycle
simply never comes up again; a new one joins the current cycle.
"""
import datetime
import json
import os

DEFAULT_SLICE = 800
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "..", "data", "step8_rotation.json")


def load_state(path=STATE_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        if isinstance(s, dict) and isinstance(s.get("done"), list):
            return {"cycle_started": s.get("cycle_started"),
                    "cycle": int(s.get("cycle") or 1),
                    "done": [str(x) for x in s["done"]]}
    except (OSError, ValueError, TypeError):
        pass
    return {"cycle_started": None, "cycle": 1, "done": []}


def save_state(state, path=STATE_FILE):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        return True
    except OSError:
        return False        # a full disk must not abort the run


def _id_of(listing):
    if isinstance(listing, dict):
        return str(listing.get("ItemID") or listing.get("itemid") or "")
    return str(listing)


def next_slice(listings, size=DEFAULT_SLICE, path=STATE_FILE):
    """(slice, state, info) -- the next `size` listings not yet done this cycle.

    `size` <= 0 means "no cap": every listing, and the cycle is reset so the
    next capped run starts clean.
    """
    state = load_state(path)
    total = len(listings)
    if size is None or size <= 0:
        state = {"cycle_started": datetime.datetime.utcnow().isoformat(),
                 "cycle": state["cycle"] + 1, "done": []}
        return list(listings), state, {"total": total, "taken": total,
                                       "cycle": state["cycle"], "wrapped": True,
                                       "remaining_after": 0}
    done = set(state["done"])
    pending = [L for L in listings if _id_of(L) not in done]
    wrapped = False
    if not pending:                      # cycle complete -> start a new one
        wrapped = True
        state = {"cycle_started": datetime.datetime.utcnow().isoformat(),
                 "cycle": state["cycle"] + 1, "done": []}
        done = set()
        pending = list(listings)
    if state["cycle_started"] is None:
        state["cycle_started"] = datetime.datetime.utcnow().isoformat()
    take = pending[:size]
    return take, state, {"total": total, "taken": len(take), "cycle": state["cycle"],
                         "wrapped": wrapped,
                         "remaining_after": max(0, len(pending) - len(take))}


def mark_done(state, listings, path=STATE_FILE):
    """Record `listings` as processed in this cycle and persist. Returns state."""
    done = list(state.get("done") or [])
    have = set(done)
    for L in listings:
        i = _id_of(L)
        if i and i not in have:
            done.append(i)
            have.add(i)
    state["done"] = done
    save_state(state, path)
    return state


def summary_line(info):
    return ("Step 8 rotation: cycle %d, %d of %d listing(s) this run, "
            "%d still pending this cycle%s"
            % (info["cycle"], info["taken"], info["total"],
               info["remaining_after"], "  [cycle restarted]" if info["wrapped"] else ""))
