#!/usr/bin/env python3
"""Pool Mesh client — GITHUB lane (no Drive, no approval cards).

Deposit a job envelope into the mailbox repo's inbox/<member>/ and
collect the result from outbox/<sender>/, exactly mirroring
mesh_send.py's semantics; only the transport differs (GitHub REST
API over plain HTTPS instead of the Drive CLI).

Usage:
  gh_mesh_send.py --to bruno --kind ping
  gh_mesh_send.py --to vision --kind shell --cmd "df -h"
  gh_mesh_send.py --init          (seed inbox/outbox/hearts layout)

Sender name comes from MESH_MEMBER (default "vision"). The mesh
token is read from mesh_key.txt beside this script (never printed).
The GitHub credential comes from gh_mesh_lib.get_token() (never
printed); with no credential the client stops and says so.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gh_mesh_lib as gh

SENDER = os.environ.get("MESH_MEMBER", "vision")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--to")
    ap.add_argument("--kind", default="shell")
    ap.add_argument("--cmd")
    ap.add_argument("--timeout-s", type=int, default=300)
    ap.add_argument("--wait", type=int, default=900)
    ap.add_argument("--init", action="store_true")
    a = ap.parse_args()

    ghtok = gh.get_token()
    if not ghtok:
        print("BLOCKED: no GitHub credential available on this VM "
              "(no custom.github-mesh connection, no "
              "github_mesh_token.txt, no GH_TOKEN/GITHUB_TOKEN, "
              "no git credential for github.com). Without one there "
              "is no approval-free write path to the mailbox repo.")
        return 3

    if a.init:
        done = gh.ensure_layout(ghtok)
        for p, st in done:
            print("seeded", p, "-> HTTP", st)
        print("layout ready in", gh.REPO)
        return 0

    if not a.to:
        print("need --to")
        return 2

    token = open(os.path.join(HERE, "mesh_key.txt")).read().strip()
    job_id = "%s-%d-%d" % (SENDER, int(time.time() * 1000), os.getpid())
    env = {"id": job_id, "from": SENDER, "to": a.to,
           "token": token, "kind": a.kind}
    if a.kind == "shell":
        env["cmd"] = a.cmd or ""
        env["timeout_s"] = a.timeout_s

    path = "inbox/%s/job-%s.json" % (a.to, job_id)
    st, resp = gh.put_file(path, json.dumps(env).encode(),
                           "mesh: job %s -> %s" % (job_id, a.to), ghtok,
                           assume_new=True)
    if st not in (200, 201):
        print("deposit failed: HTTP", st, str(resp)[:200])
        return 1
    print("deposited", job_id, "->", a.to, "via GitHub lane (%s)" % path)

    rpath = "outbox/%s/result-%s.json" % (SENDER, job_id)
    deadline = time.time() + a.wait
    etag = None
    while time.time() < deadline:
        st, out, hdrs = gh.get_path_h(rpath, ghtok, etag)
        etag = hdrs.get("ETag") or hdrs.get("Etag") or etag
        if st == 200 and isinstance(out, dict) \
                and out.get("type") == "file":
            import base64
            result = json.loads(base64.b64decode(out["content"]).decode())
            print(json.dumps(result, ensure_ascii=False, indent=1)[:4000])
            return 0 if result.get("status") == "done" else 1
        time.sleep(1)
    print("timed out waiting for result")
    return 1


if __name__ == "__main__":
    sys.exit(main())
