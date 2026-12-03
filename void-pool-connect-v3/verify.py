#!/usr/bin/env python3
"""VOID Pool member self-verify (JOIN-BLOCK v3, door-only join).

Checks each door's GET /pool for the member and waits (up to
--wait seconds) for it to show LIVE somewhere: a node registers
within seconds of its unit starting, and the door marks it live
from that moment. Prints one line per door and a final verdict:

  CONNECTED: <member> is live at a door (invite join, door-only).

Exit code 0 only for CONNECTED.
"""
import argparse
import json
import sys
import time
import urllib.request


def get_json(url, timeout=30):
    # Transport failures retry; HTTP codes do not (the house
    # discipline, same as the node's http helper).
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent":
                              "Mozilla/5.0 (void-pool-verify)",
                              "Connection": "close"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def door_check(member, base):
    try:
        pool = get_json(base.rstrip("/") + "/pool")
    except Exception as e:
        return "UNREACHABLE (%s)" % str(e)[:80], False
    members = pool.get("members") or pool.get("pool") or []
    if isinstance(members, dict):
        members = list(members.values())
    for rec in members:
        if rec.get("member") == member or rec.get("name") == member:
            live = rec.get("status") in ("live", "up", "online")
            contribs = [c for c in rec.get("contributions", [])
                        if isinstance(c, dict)]
            if not live:
                live = any(c.get("status") == "live"
                           for c in contribs)
            kinds = [c.get("kind") for c in contribs]
            return ("LIVE=%s kinds=%s via_invite=%s"
                    % (live, ",".join(k for k in kinds if k),
                       rec.get("via_invite"))), live
    return "ABSENT", False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--member", required=True)
    ap.add_argument("--doors", default="")
    ap.add_argument("--wait", type=int, default=90)
    a = ap.parse_args()
    doors = [d.strip() for d in a.doors.split(",") if d.strip()]
    deadline = time.time() + a.wait
    while True:
        door_live = False
        lines = []
        for d in doors:
            res, live = door_check(a.member, d)
            lines.append("door %-46s -> %s" % (d, res))
            door_live = door_live or live
        if door_live or time.time() >= deadline:
            for line in lines:
                print(line)
            if door_live:
                print("CONNECTED: %s is live at a door (invite "
                      "join, door-only)." % a.member)
                return 0
            print("NOT CONNECTED: %s — no door shows it live "
                  "after %ss. The node re-registers on its own; "
                  "re-run verify.py in a few minutes before "
                  "escalating." % (a.member, a.wait))
            return 1
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
