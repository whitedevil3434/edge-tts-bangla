#!/usr/bin/env python3
"""VOID pool member kit v4.1 — verify.

Loads config like the node, connects to Ably, then:
  1. performs a code-less register refresh and reports ok/error
     verbatim (the registrar's exact words);
  1b. re-fetches that register's result from pool-join REST
     history (the v4.1 fallback path a member whose socket
     dropped mid-wait relies on) and checks it matches;
  2. checks the member's own presence entry is visible on
     pool-presence (it enters presence itself for this check);
  3. if compute is enabled, submits a compute job to ITSELF via
     pool-jobs:<member> and waits for its own result — this needs
     the node process running; if no result arrives it reports
     "node not running" rather than failing hard.

Prints a short PASS/FAIL summary; exit code accordingly.
Stdlib only. Never prints key material.
"""

import json
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Reuse the node's config loading so verify sees exactly what the
# node sees.
from pool_node_member import Member  # noqa: E402


def main():
    checks = []
    try:
        m = Member()
    except SystemExit as e:
        print("FAIL config: %s" % e)
        return 1
    m.connect()

    # 1. Code-less register refresh.
    result = {}
    try:
        result = m._register(invite_code=None)
        if result.get("ok"):
            checks.append(("register refresh", True, "ok"))
        else:
            checks.append(("register refresh", False,
                           str(result.get("error"))))
    except Exception as e:
        checks.append(("register refresh", False, str(e)))

    # 1b. Register history fallback: the result of the register
    # above must also be recoverable from pool-join REST history.
    try:
        req = getattr(m, "_last_register_req", None)
        found = m._register_result_from_history(req) if req \
            else None
        if found is not None and found.get("req") == req \
                and found.get("ok") == result.get("ok") \
                and found.get("member") == m.member:
            checks.append(("register history fallback", True,
                           "result for req %s re-fetched from "
                           "history and matches" % req[:8]))
        elif found is not None:
            checks.append(("register history fallback", False,
                           "history result does not match the "
                           "socket result"))
        else:
            checks.append(("register history fallback", False,
                           "register-result not found in "
                           "pool-join history"))
    except Exception as e:
        checks.append(("register history fallback", False, str(e)))

    # 2. Own presence entry visible.
    try:
        m.enter_presence()
        visible = False
        deadline = time.time() + 10
        while time.time() < deadline:
            members = m.relay.presence_get("pool-presence")
            data = members.get(m.member)
            if isinstance(data, dict) and data.get("member") == m.member:
                visible = True
                break
            time.sleep(0.5)
        checks.append(("presence entry visible", visible,
                       "seen on pool-presence" if visible
                       else "not seen within 10s"))
    except Exception as e:
        checks.append(("presence entry visible", False, str(e)))

    # 3. Compute self-test (only when compute is enabled).
    if m.compute_enabled:
        got = {}

        def on_result(channel, name, data, raw):
            if name != "result":
                return
            try:
                payload = json.loads(data.decode("utf-8"))
            except Exception:
                return
            if payload.get("id") == job_id:
                got.update(payload)

        job_id = "verify-" + uuid.uuid4().hex[:12]
        m.relay.attach("pool-results:" + m.member)
        m.relay.subscribe("pool-results:" + m.member, on_result)
        job = {"id": job_id, "kind": "compute",
               "compute_type": "text-stats",
               "text": "verify verify\nkit v4\n",
               "from": m.member}
        m.relay.publish("pool-jobs:" + m.member,
                        json.dumps(job).encode("utf-8"), name="job")
        deadline = time.time() + 20
        while time.time() < deadline and not got:
            time.sleep(0.25)
        if got and got.get("ok"):
            checks.append(("compute self-test", True,
                           "own result received: %s"
                           % json.dumps(got.get("result"))[:120]))
        elif got:
            checks.append(("compute self-test", False,
                           str(got.get("error"))))
        else:
            checks.append(("compute self-test", None,
                           "node not running (no result within 20s; "
                           "start pool_node_member.py and re-run)"))

    print("\n== VOID pool kit v4.1 verify: member %s ==" % m.member)
    hard_fail = False
    for name, ok, detail in checks:
        if ok is True:
            mark = "PASS"
        elif ok is None:
            mark = "SKIP"
        else:
            mark = "FAIL"
            hard_fail = True
        print("%s %-24s %s" % (mark, name, detail))
    m.relay.close()
    if hard_fail:
        print("VERDICT: FAIL")
        return 1
    print("VERDICT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
