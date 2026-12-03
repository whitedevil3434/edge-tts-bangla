#!/usr/bin/env python3
"""Pool Mesh node — GITHUB lane poller (no Drive, no approval cards).

Polls the mailbox repo's inbox/<member>/ over the plain GitHub REST
API, executes envelopes with the same semantics as mesh_node.py
(token + addressee check, ping -> pong + machine facts, shell ->
captured run), writes results to outbox/<sender>/, and publishes a
heart at hearts/<member>.json.

Usage:
  gh_mesh_node.py [--interval 3] [--once]

Member name from MESH_MEMBER (default "vision"). Mesh token from
mesh_key.txt; GitHub credential from gh_mesh_lib.get_token(). With
no GitHub credential the node refuses to start and says why.
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gh_mesh_lib as gh

MEMBER = os.environ.get("MESH_MEMBER", "vision")
STATE_F = os.path.join(HERE, "gh_mesh_state.json")
KINDS = ["ping", "shell"]


def machine_facts():
    def sh(cmd):
        try:
            return subprocess.run(cmd, shell=True, capture_output=True,
                                  text=True, timeout=15).stdout.strip()
        except Exception:
            return ""
    return {
        "hostname": sh("hostname"),
        "cpus": sh("nproc"),
        "mem_mb": sh("free -m | awk 'NR==2{print $2}'"),
        "disk_free_gb": sh("df -BG ~/ | awk 'NR==2{print $4}'"),
        "load1": sh("cut -d' ' -f1 /proc/loadavg"),
    }


def load_state():
    try:
        return json.load(open(STATE_F))
    except Exception:
        return {"seen": []}


def save_state(st):
    tmp = STATE_F + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_F)


def execute(env):
    kind = env.get("kind")
    if kind == "ping":
        return {"status": "done", "exit": 0, "pong": True,
                "facts": machine_facts(), "secs": 0.1}
    if kind == "shell":
        t0 = time.time()
        try:
            r = subprocess.run(env.get("cmd", ""), shell=True,
                               capture_output=True, text=True,
                               timeout=int(env.get("timeout_s", 300)))
            return {"status": "done", "exit": r.returncode,
                    "stdout": r.stdout[-4000:], "stderr": r.stderr[-1000:],
                    "secs": round(time.time() - t0, 2)}
        except subprocess.TimeoutExpired:
            return {"status": "failed", "stderr": "timeout",
                    "secs": round(time.time() - t0, 2)}
    return {"status": "failed", "stderr": "unknown kind %s" % kind}


def publish_heart(ghtok, mesh_token):
    heart = {"member": MEMBER, "ts": int(time.time()), "kinds": KINDS,
             "facts": machine_facts(), "v": "gh1"}
    gh.put_file("hearts/%s.json" % MEMBER, json.dumps(heart).encode(),
                "mesh: heart %s" % MEMBER, ghtok)


_INBOX_ETAG = None


def sweep(ghtok, mesh_token, st):
    global _INBOX_ETAG
    changed, names, _INBOX_ETAG, _ = gh.list_dir_conditional(
        "inbox/%s" % MEMBER, ghtok, _INBOX_ETAG)
    if not changed:
        return
    for name in names:
        if not (name.startswith("job-") and name.endswith(".json")):
            continue
        job_id = name[len("job-"):-len(".json")]
        if job_id in st["seen"]:
            continue
        raw = gh.read_file("inbox/%s/%s" % (MEMBER, name), ghtok)
        if not raw:
            continue
        try:
            env = json.loads(raw.decode())
        except Exception:
            st["seen"].append(job_id)
            continue
        result = {"id": job_id, "from": MEMBER, "to": env.get("from"),
                  "received": int(time.time())}
        if env.get("to") != MEMBER or env.get("token") != mesh_token:
            result.update({"status": "rejected",
                           "stderr": "bad token or addressee"})
        else:
            result.update(execute(env))
        rpath = "outbox/%s/result-%s.json" % (env.get("from"), job_id)
        gh.put_file(rpath, json.dumps(result).encode(),
                    "mesh: result %s" % job_id, ghtok, assume_new=True)
        gh.delete_file("inbox/%s/%s" % (MEMBER, name),
                       "mesh: consumed %s" % job_id, ghtok)
        st["seen"].append(job_id)
        st["seen"] = st["seen"][-500:]
        save_state(st)
        print("served", job_id, result.get("status"), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=3)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()

    ghtok = gh.get_token()
    if not ghtok:
        print("BLOCKED: no GitHub credential available on this VM "
              "(no custom.github-mesh connection, no "
              "github_mesh_token.txt, no GH_TOKEN/GITHUB_TOKEN, "
              "no git credential for github.com). The GitHub lane "
              "cannot poll or publish without one.")
        return 3
    mesh_token = open(os.path.join(HERE, "mesh_key.txt")).read().strip()
    st = load_state()
    print("gh mesh node up as %s (repo %s)" % (MEMBER, gh.REPO),
          flush=True)
    publish_heart(ghtok, mesh_token)
    last_heart = time.time()
    if a.once:
        sweep(ghtok, mesh_token, st)
        return 0
    while True:
        try:
            sweep(ghtok, mesh_token, st)
            if time.time() - last_heart >= 60:
                publish_heart(ghtok, mesh_token)
                last_heart = time.time()
        except Exception as e:
            print("cycle error:", e, flush=True)
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
