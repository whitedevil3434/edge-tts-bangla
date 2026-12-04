#!/usr/bin/env python3
"""VOID pool member kit v4.1 — installer.

Copies the kit .py files into the install dir, py_compile-checks
them, optionally copies an Ably key file in (mode 0600), and
writes a member.env template. Refuses to overwrite an existing
member_key.txt (that file is the member identity; a fresh invite
is the reset path if it is ever lost).

Usage:
  python3 install.py [--dir ~/.void-pool-member]
                     [--ably-key PATH] [--member NAME]

Stdlib only.
"""

import argparse
import os
import py_compile
import shutil
import sys

KIT_FILES = ["pool_node_member.py", "ably_relay.py", "wsmini.py",
             "pool_compute_types.py", "install.py", "verify.py"]
HERE = os.path.dirname(os.path.abspath(__file__))

MEMBER_ENV_TEMPLATE = """\
# VOID pool member kit v4.1 — environment for pool_node_member.py.
# Fill in, then:  set -a; . ./member.env; set +a
# (or pass the same variables to your service manager.)

# REQUIRED: your member name (exact, case-sensitive, as minted).
POOL_MEMBER={member}

# One-time invite code from your JOIN BLOCK v4. Used once, for the
# first register only; later runs re-register code-less. You may
# delete this line after the first successful register.
#POOL_INVITE_CODE=

# Path to the Ably app key file the Keeper handed you out-of-band.
# Default: ably.key beside pool_node_member.py, else
# ~/.void-pool-member/ably.key
#ABLY_KEY_FILE=

# ="1" advertises and fulfils the compute kind.
#POOL_COMPUTE_ABLY=

# Your OWN local gateway house key file (optional). Without it the
# gateway kinds (chat/image/voice/video) are not advertised.
#MEMBER_GATEWAY_KEY_FILE=

# State dir (member key + dedupe state). Default ~/.void-pool-member
#MEMBER_STATE_DIR=
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", default=os.path.expanduser(
        "~/.void-pool-member"), help="install dir")
    ap.add_argument("--ably-key", default=None,
                    help="path to the Ably key file to copy in")
    ap.add_argument("--member", default=None, help="member name")
    args = ap.parse_args()

    dest = os.path.expanduser(args.dir)
    os.makedirs(dest, exist_ok=True)

    member_key = os.path.join(dest, "member_key.txt")
    if os.path.exists(member_key):
        print("note: %s already exists — leaving it untouched "
              "(it is never overwritten)." % member_key)

    for name in KIT_FILES:
        src = os.path.join(HERE, name)
        if not os.path.exists(src):
            print("MISSING kit file: %s" % src)
            return 1
        target = os.path.join(dest, name)
        if os.path.abspath(src) != os.path.abspath(target):
            shutil.copyfile(src, target)
        print("installed %s" % target)

    for name in KIT_FILES:
        target = os.path.join(dest, name)
        try:
            py_compile.compile(target, doraise=True)
        except py_compile.PyCompileError as e:
            print("COMPILE FAILED: %s\n%s" % (target, e))
            return 1
    print("py_compile: all kit files OK")

    if args.ably_key:
        src = os.path.expanduser(args.ably_key)
        if not os.path.exists(src):
            print("ably key file not found: %s" % src)
            return 1
        target = os.path.join(dest, "ably.key")
        shutil.copyfile(src, target)
        os.chmod(target, 0o600)
        print("installed %s (mode 0600)" % target)

    env_path = os.path.join(dest, "member.env")
    if not os.path.exists(env_path):
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(MEMBER_ENV_TEMPLATE.format(
                member=args.member or "{{MEMBER}}"))
        print("wrote %s (template — fill in POOL_MEMBER and the "
              "invite code)" % env_path)
    else:
        print("note: %s already exists — leaving it untouched."
              % env_path)

    print("""
Next steps:
  1. Place the Ably key file at %s
     (or re-run with --ably-key PATH). Never print it.
  2. Edit %s: set POOL_MEMBER and POOL_INVITE_CODE.
  3. Run:  python3 verify.py     (checks presence + register)
  4. Run:  python3 pool_node_member.py   and keep it running.
""" % (os.path.join(dest, "ably.key"), env_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
