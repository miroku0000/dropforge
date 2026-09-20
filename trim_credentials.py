"""
One-time cleanup of credentials.txt.

The token-refresh code used to append a "# OAuth token auto-refreshed ..." line
on EVERY refresh (twice a day since March 2026), and a developer-portal page was
pasted into the file at some point, so it grew to ~600 lines of noise around a
dozen real settings. The refresh code no longer appends (fixed 2026-09-19); this
strips the accumulated noise once.

Keeps: every `key=value` line (unchanged, in order) and the section comments
(OAuth Application Token / Personal OAuth Token / eBay login / Gmail SMTP).
Drops: refresh stamps, "Token expires at" stamps, pasted portal text, blank runs.

Backs up first to credentials_backup_<timestamp>.txt (gitignored).

Usage:
    python trim_credentials.py --dry-run     # show what would be kept
    python trim_credentials.py               # back up + rewrite
"""

import re
import sys
import shutil
from datetime import datetime

SRC = "credentials.txt"
KEEP_COMMENT = re.compile(r"^#\s*(OAuth Application Token|This is an Application|Personal OAuth Token|"
                          r"This is a User Access|eBay login|Gmail SMTP)")


def trimmed(lines):
    out = []
    for l in lines:
        s = l.strip()
        if re.match(r"^\w+\s*=", s):
            out.append(s)
        elif s.startswith("#") and KEEP_COMMENT.match(s):
            if out and out[-1] != "":
                out.append("")
            out.append(s)
    return out


def main():
    dry = "--dry-run" in sys.argv
    lines = open(SRC, encoding="utf-8", errors="ignore").read().splitlines()
    out = trimmed(lines)
    keys = [l.split("=")[0].strip() for l in out if "=" in l]
    print(f"{len(lines)} lines -> {len(out)}; keys kept: {keys}")
    if dry:
        print("\n".join(re.sub(r"=.*", "=...", l) for l in out))
        return
    bak = "credentials_backup_%s.txt" % datetime.now().strftime("%Y%m%d_%H%M%S")
    shutil.copyfile(SRC, bak)
    with open(SRC, "w", encoding="utf-8") as f:
        f.write("\n".join(out).rstrip("\n") + "\n")
    print(f"backup: {bak}; {SRC} rewritten")


if __name__ == "__main__":
    main()
