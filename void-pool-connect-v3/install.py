#!/usr/bin/env python3
"""VOID Pool member installer (JOIN-BLOCK v3) — KEYLESS invite join.

Flow:
  1. A member key is generated ON THIS MACHINE (member_key.txt,
     chmod 600) if one does not exist yet. It never leaves the
     machine; only its SHA-256 fingerprint (key_fp) is sent.
  2. The one-time invite code from the join block is redeemed at
     the FIRST door: POST /pool/register with {invite_code,
     key_fp}. The door checks the code (bound to this member
     name, unused, unexpired), BURNS it, and issues this member's
     personal pool key. No house token is involved anywhere.
  3. The door-lane node is installed as ONE systemd unit, BY NAME
     (<prefix>void-pool-node.service), and self-verifies.

Idempotency: re-running is safe. If this machine already redeemed
an invite (redeem.json beside this file) and you run again with
the SAME code (or none), redemption is skipped and the install
just refreshes config + unit + verify. A NEW code is always
redeemed — that is also the reset path if member_key.txt was lost
(the door overwrites the stored fingerprint on an invite redeem).

Secrets are taken from files or the environment, never from argv,
and are never printed:
  INVITE_CODE_VALUE env, or invite_code.txt beside this file
  --gateway-key-file PATH   your local gateway's key.txt
                            (X-Voice-Key), if your house runs the
                            voice-service gateway stack

Usage:
  python3 install.py --member NAME [--prefix tm-] [--kinds chat]
                     [--doors URL,URL]
                     [--gateway http://127.0.0.1:8323]
                     [--chat-heart PATH] [--gateway-key-file PATH]
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DOORS = ("https://void-pool-door.onrender.com,"
                 "https://void.rizikecosystem.com")
PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")
MEMBER_KEY_FILE = os.path.join(HERE, "member_key.txt")
REDEEM_FILE = os.path.join(HERE, "redeem.json")


def sh(cmd, **kw):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, **kw)


def write(path, content, mode=0o644):
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)


def post_json(url, body, timeout=60):
    """One POST with the house discipline: Connection: close (the
    doors' request-gluing trap), retries on transport failures
    only, never on HTTP codes. Returns (status, parsed_json)."""
    data = json.dumps(body).encode()
    last = None
    for attempt in range(4):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "Connection": "close",
                     "User-Agent": "Mozilla/5.0 (void-pool-install)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode())
            except Exception:
                return e.code, {}
        except Exception as e:
            last = e
            time.sleep(3)
    raise RuntimeError("door unreachable after retries: %s" % last)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--member", required=True)
    ap.add_argument("--prefix", default="")
    ap.add_argument("--kinds", default="chat")
    ap.add_argument("--doors", default=DEFAULT_DOORS)
    ap.add_argument("--gateway", default="http://127.0.0.1:8323")
    ap.add_argument("--chat-heart", default="")
    ap.add_argument("--gateway-key-file", default="")
    ap.add_argument("--token-health", type=int, default=-1)
    a = ap.parse_args()
    m = a.member
    doors = [d.strip().rstrip("/") for d in a.doors.split(",")
             if d.strip()]
    kinds = [k.strip() for k in a.kinds.split(",") if k.strip()]

    # -- 1. member key: generated HERE, never transmitted ---------
    if os.path.exists(MEMBER_KEY_FILE):
        member_key = open(MEMBER_KEY_FILE).read().strip()
        print("member key: existing (generated on this machine)")
    else:
        member_key = secrets.token_urlsafe(32)
        write(MEMBER_KEY_FILE, member_key + "\n", 0o600)
        print("member key: generated on this machine (value not "
              "shown)")
    key_fp = hashlib.sha256(member_key.encode()).hexdigest()

    # -- 2. invite redemption at the first door -------------------
    code = (os.environ.get("INVITE_CODE_VALUE") or "").strip()
    if not code and os.path.exists(os.path.join(HERE,
                                                "invite_code.txt")):
        code = open(os.path.join(HERE,
                                 "invite_code.txt")).read().strip()
    code_hash = (hashlib.sha256(code.encode()).hexdigest()
                 if code else "")
    redeemed = {}
    if os.path.exists(REDEEM_FILE):
        try:
            redeemed = json.load(open(REDEEM_FILE))
        except Exception:
            redeemed = {}
    already = (redeemed.get("member") == m and code_hash
               and redeemed.get("code_sha256") == code_hash)
    joined_before = (redeemed.get("member") == m
                     and os.path.exists(MEMBER_KEY_FILE))
    if already:
        print("invite: already redeemed on this machine — "
              "skipping redemption (idempotent re-run)")
    elif not code:
        if joined_before:
            print("invite: none presented, but this machine "
                  "joined before — refreshing install only")
        else:
            print("ERROR: no invite code. Put invite_code.txt "
                  "beside install.py (or set INVITE_CODE_VALUE) "
                  "with the one-time code from your join block, "
                  "then re-run. Nothing was installed.")
            return 2
    if code and not already:
        body = {"member": m,
                "contributions": [{"kind": k, "mode": "node"}
                                  for k in kinds],
                "invite_code": code, "key_fp": key_fp}
        try:
            st, out = post_json(doors[0] + "/pool/register", body)
        except RuntimeError as e:
            print("ERROR: %s" % e)
            print("The invite can only be redeemed at the first "
                  "door (%s). Nothing was installed." % doors[0])
            return 3
        if st != 200 or not out.get("pool_key"):
            print("ERROR: invite redemption refused by %s "
                  "(HTTP %s): %s" % (doors[0], st,
                                     out.get("error", out)))
            print("Do not retry the same code blindly: if the "
                  "door says it is used / expired / for another "
                  "member, ask your human for a fresh join block. "
                  "Nothing was installed.")
            return 3
        write(os.path.join(HERE, "pool_key.redeem.txt"),
              out["pool_key"] + "\n", 0o600)
        write(REDEEM_FILE, json.dumps({
            "member": m, "door": doors[0],
            "code_sha256": code_hash,
            "redeemed_at": int(time.time())}) + "\n", 0o600)
        print("invite: redeemed at %s — code burned, personal "
              "pool key issued (stored in pool_key.redeem.txt, "
              "value not shown)" % doors[0])

    # -- 3. config -------------------------------------------------
    env = {
        "POOL_MEMBER": m,
        "POOL_URLS": ",".join(doors),
        "POOL_KINDS": a.kinds,
        "POOL_GATEWAY": a.gateway,
        "POOL_MEMBER_KEY_FILE": MEMBER_KEY_FILE,
        "HOME": os.path.expanduser("~"),
        "PATH": "/opt/hatch/bin:/usr/local/bin:/usr/bin:/bin",
    }
    if a.chat_heart:
        env["POOL_CHAT_HEART"] = a.chat_heart
    for v in PROXY_VARS:
        if os.environ.get(v):
            env[v] = os.environ[v]
    write(os.path.join(HERE, "member.env"),
          "".join("%s=%s\n" % kv for kv in sorted(env.items())),
          0o600)
    if a.gateway_key_file:
        dst = os.path.join(HERE, "key.txt")
        if os.path.abspath(a.gateway_key_file) == os.path.abspath(dst):
            os.chmod(dst, 0o600)
            print("gateway key already in place (value not shown)")
        else:
            shutil.copyfile(a.gateway_key_file, dst)
            os.chmod(dst, 0o600)
            print("gateway key installed (value not shown)")
    if a.token_health >= 0:
        write(os.path.join(HERE, "token-health.json"),
              json.dumps({"provider": "muse",
                          "percent": a.token_health}) + "\n")

    # -- 4. unit (BY NAME — never a glob) ---------------------------
    pool_unit = a.prefix + "void-pool-node.service"
    body = """[Unit]
Description=VOID Pool node (member %s, door lane, invite join)
After=network.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=%s
EnvironmentFile=%s/member.env
ExecStart=/usr/bin/python3 -u %s/pool_node_member.py
Restart=always
RestartSec=2
TimeoutStopSec=10
KillMode=control-group
StandardOutput=append:/var/tmp/%s.log
StandardError=append:/var/tmp/%s.log

[Install]
WantedBy=default.target
""" % (m, HERE, HERE, HERE,
       pool_unit.replace(".service", ""),
       pool_unit.replace(".service", ""))
    dst = "/etc/systemd/system/" + pool_unit
    write(dst, body)
    print("unit written:", dst)
    sh(["systemctl", "daemon-reload"])
    sh(["systemctl", "enable", "--now", pool_unit])
    sh(["systemctl", "restart", pool_unit])

    # -- 5. self-verify ---------------------------------------------
    print("\n--- self-verify (member %s) ---" % m, flush=True)
    r = sh([sys.executable, os.path.join(HERE, "verify.py"),
            "--member", m, "--doors", ",".join(doors)])
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
