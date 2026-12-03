#!/usr/bin/env python3
"""VOID Pool member installer (JOIN-BLOCK v2) — idempotent.

Installs the member's two lanes as systemd units, BY NAME:
  <prefix>void-pool-node.service     door lane (pool_node_member.py)
  <prefix>void-gh-mesh-node.service  GitHub mesh lane (gh_mesh_node.py)

Re-running is safe: config and unit files are rewritten, services
restarted, the door registration self-heals (the node re-registers
and the door rotates its key). Nothing is ever installed under a
glob; the retired canary unit is never touched.

Secrets are taken from files or the environment, never from argv,
and are never printed:
  --gateway-key-file PATH   your local gateway's key.txt (X-Voice-Key)
  --gh-token-file PATH      fine-grained GitHub PAT for the mailbox
                            repo (optional where a Muse
                            custom.github-mesh connection exists)
  MESH_TOKEN_VALUE env      the shared mesh token -> mesh_key.txt
                            (or drop mesh_key.txt in this dir first;
                            without it the mesh lane is skipped and
                            the door lane still installs)

Usage:
  python3 install.py --member NAME [--prefix tm-] [--kinds chat]
                     [--doors URL,URL] [--gateway http://127.0.0.1:8323]
                     [--chat-heart PATH] [--token-health 0-100]
"""
import argparse
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DOORS = ("https://void-pool-door.onrender.com,"
                 "https://void-pool.its-sabbir69.workers.dev")
PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")


def sh(cmd, **kw):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, **kw)


def write(path, content, mode=0o644):
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--member", required=True)
    ap.add_argument("--prefix", default="")
    ap.add_argument("--kinds", default="chat")
    ap.add_argument("--doors", default=DEFAULT_DOORS)
    ap.add_argument("--gateway", default="http://127.0.0.1:8323")
    ap.add_argument("--chat-heart", default="")
    ap.add_argument("--gateway-key-file", default="")
    ap.add_argument("--gh-token-file", default="")
    ap.add_argument("--token-health", type=int, default=-1)
    a = ap.parse_args()
    m = a.member

    # -- config ------------------------------------------------------
    env = {
        "POOL_MEMBER": m,
        "MESH_MEMBER": m,
        "POOL_URLS": a.doors,
        "POOL_KINDS": a.kinds,
        "POOL_GATEWAY": a.gateway,
        "HOME": os.path.expanduser("~"),
        "PATH": "/opt/hatch/bin:/usr/local/bin:/usr/bin:/bin",
    }
    if a.chat_heart:
        env["POOL_CHAT_HEART"] = a.chat_heart
    for v in PROXY_VARS:
        if os.environ.get(v):
            env[v] = os.environ[v]
    write(os.path.join(HERE, "member.env"),
          "".join("%s=%s\n" % kv for kv in sorted(env.items())), 0o600)

    if a.gateway_key_file:
        dst = os.path.join(HERE, "key.txt")
        shutil.copyfile(a.gateway_key_file, dst)
        os.chmod(dst, 0o600)
        print("gateway key installed (value not shown)")
    if a.gh_token_file:
        dst = os.path.join(HERE, "github_mesh_token.txt")
        shutil.copyfile(a.gh_token_file, dst)
        os.chmod(dst, 0o600)
        print("github token file installed (value not shown)")
    mesh_tok = os.environ.get("MESH_TOKEN_VALUE", "").strip()
    mesh_key = os.path.join(HERE, "mesh_key.txt")
    if mesh_tok:
        write(mesh_key, mesh_tok + "\n", 0o600)
        print("mesh key installed (value not shown)")
    have_mesh = os.path.exists(mesh_key)
    if a.token_health >= 0:
        import json
        write(os.path.join(HERE, "token-health.json"),
              json.dumps({"provider": "muse",
                          "percent": a.token_health}) + "\n")

    # -- units (BY NAME — never a glob) -------------------------------
    def unit(name, desc, script, args=""):
        body = """[Unit]
Description=%s
After=network.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=%s
EnvironmentFile=%s/member.env
ExecStart=/usr/bin/python3 -u %s/%s %s
Restart=always
RestartSec=2
TimeoutStopSec=10
KillMode=control-group
StandardOutput=append:/var/tmp/%s.log
StandardError=append:/var/tmp/%s.log

[Install]
WantedBy=default.target
""" % (desc, HERE, HERE, HERE, script, args,
       name.replace(".service", ""), name.replace(".service", ""))
        dst = "/etc/systemd/system/" + name
        write(dst, body)
        print("unit written:", dst)

    pool_unit = a.prefix + "void-pool-node.service"
    gh_unit = a.prefix + "void-gh-mesh-node.service"
    unit(pool_unit, "VOID Pool node (member %s, door lane)" % m,
         "pool_node_member.py")
    if have_mesh:
        unit(gh_unit, "VOID Pool mesh node (member %s, GitHub lane)" % m,
             "gh_mesh_node.py", "--interval 3")
    else:
        print("NOTE: no mesh token -> GitHub lane NOT installed "
              "(door lane only). Drop mesh_key.txt here and re-run.")

    sh(["systemctl", "daemon-reload"])
    sh(["systemctl", "enable", "--now", pool_unit])
    if have_mesh:
        sh(["systemctl", "enable", "--now", gh_unit])
    sh(["systemctl", "restart", pool_unit])
    if have_mesh:
        sh(["systemctl", "restart", gh_unit])

    # -- self-verify ---------------------------------------------------
    print("\n--- self-verify (member %s) ---" % m, flush=True)
    r = sh([sys.executable, os.path.join(HERE, "verify.py"),
            "--member", m, "--doors", a.doors])
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
