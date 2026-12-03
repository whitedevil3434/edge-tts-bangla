#!/usr/bin/env python3
"""VOID Pool member self-verify (JOIN-BLOCK v2).

Checks, with evidence:
  1. the member shows LIVE at each door's GET /pool;
  2. the member's GitHub-lane heart (hearts/<member>.json in the
     mailbox repo) is fresh (< 240 s old).
Prints one line per check and a final verdict:
  CONNECTED  — live at >=1 door AND heart fresh
  PARTIAL    — exactly one of the two
  NOT CONNECTED — neither
Exit code 0 only for CONNECTED.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

EXTRA_POOL_URLS = ["https://void.rizikecosystem.com"]


def get_json(url, timeout=30):
    # The sandbox egress proxy intermittently truncates urllib
    # reads (IncompleteRead); retry transport failures, never
    # HTTP codes (same discipline as the node's http helper).
    import time as _t
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent":
                              "Mozilla/5.0 (void-pool-verify)"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            _t.sleep(2)
    raise last


def door_check(member, base):
    try:
        pool = get_json(base.rstrip("/") + "/pool")
    except Exception as e:
        return "UNREACHABLE (%s)" % str(e)[:80]
    members = pool.get("members") or pool.get("pool") or []
    if isinstance(members, dict):
        members = list(members.values())
    for rec in members:
        if rec.get("member") == member or rec.get("name") == member:
            # Render door: member-level "status". CF door:
            # per-contribution "status". Accept either.
            live = rec.get("status") in ("live", "up", "online")
            contribs = [c for c in rec.get("contributions", [])
                        if isinstance(c, dict)]
            if not live:
                live = any(c.get("status") == "live" for c in contribs)
            kinds = [c.get("kind") for c in contribs]
            return "LIVE=%s kinds=%s" % (live, ",".join(k for k in kinds if k))
    return "ABSENT"


def heart_check(member):
    try:
        import gh_mesh_lib as gh
        tok = gh.get_token()
        if not tok:
            return "NO-CREDENTIAL"
        raw = gh.read_file("hearts/%s.json" % member, tok)
        if not raw:
            return "ABSENT"
        h = json.loads(raw.decode())
        age = int(time.time()) - int(h.get("ts", 0))
        return "FRESH age=%ds" % age if age < 240 else "STALE age=%ds" % age
    except Exception as e:
        return "ERROR (%s)" % str(e)[:80]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--member", required=True)
    ap.add_argument("--doors", default="")
    a = ap.parse_args()
    doors = [d.strip() for d in a.doors.split(",") if d.strip()]
    for extra in EXTRA_POOL_URLS:
        if extra not in doors:
            doors.append(extra)
    door_live = False
    for d in doors:
        res = door_check(a.member, d)
        print("door %-52s -> %s" % (d, res))
        if res.startswith("LIVE=True"):
            door_live = True
    heart = heart_check(a.member)
    print("github heart hearts/%s.json -> %s" % (a.member, heart))
    heart_ok = heart.startswith("FRESH")
    if door_live and heart_ok:
        print("CONNECTED: %s is live at a door and its mesh heart "
              "is fresh." % a.member)
        return 0
    if door_live or heart_ok:
        print("PARTIAL: %s — door_live=%s heart=%s"
              % (a.member, door_live, heart))
        return 1
    print("NOT CONNECTED: %s — no door shows it live and no fresh "
          "heart." % a.member)
    return 1


if __name__ == "__main__":
    sys.exit(main())
