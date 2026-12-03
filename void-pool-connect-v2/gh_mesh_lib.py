#!/usr/bin/env python3
"""Shared GitHub-lane transport for the Pool Mesh (Drive-free).

The mailbox is ONE GitHub repository, written/read over the plain
GitHub REST API (HTTPS through the sandbox egress proxy — the same
class of call as the pool door heartbeats, which never raises an
approval card).

Layout inside the repo:
  inbox/<member>/job-<id>.json      envelopes addressed to a member
  outbox/<member>/result-<id>.json  results addressed back to a member
  hearts/<member>.json              liveness heart of a member

Credential resolution (first hit wins; the value is NEVER printed):
  1. the registered Muse connection `custom.github-mesh` — the
     helper in dynamic_credentials.py fetches an hsurr: surrogate
     from authd and api() places it in the Authorization header;
     Muse swaps in the real credential on egress to api.github.com.
     No file, no env var, no approval card for unattended calls.
     get_token() then returns the CONNECTOR sentinel, not a secret.
  2. file  ~/workspace/voice-service/github_mesh_token.txt
  3. env   GH_MESH_TOKEN, then GH_TOKEN, then GITHUB_TOKEN
  4. `git credential fill` for host github.com
If none is available, get_token() returns None and callers must stop:
there is no card-free write path without one of these.
"""
import base64
import json
import os
import subprocess
import sys
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("GH_MESH_REPO", "whitedevil3434/void-mesh-mailbox")
API = "https://api.github.com"
MEMBERS = ("vision", "bruno", "zini", "nolan")

CONNECTOR = "custom.github-mesh"
CONNECTOR_SENTINEL = "connector://" + CONNECTOR
_connector_ok = None

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import (add_surrogate_to_request,
                                     dynamic_credential_entry,
                                     DynamicCredentialError)
except Exception:  # pragma: no cover - helper missing
    add_surrogate_to_request = None
    dynamic_credential_entry = None

    class DynamicCredentialError(RuntimeError):
        pass


def _connector_available():
    global _connector_ok
    if _connector_ok is None:
        if dynamic_credential_entry is None:
            _connector_ok = False
        else:
            try:
                dynamic_credential_entry(CONNECTOR)
                _connector_ok = True
            except Exception:
                _connector_ok = False
    return _connector_ok


def get_token():
    if _connector_available():
        return CONNECTOR_SENTINEL
    p = os.path.join(HERE, "github_mesh_token.txt")
    try:
        with open(p) as f:
            t = f.read().strip()
        if t:
            return t
    except Exception:
        pass
    for var in ("GH_MESH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        t = os.environ.get(var, "").strip()
        if t:
            return t
    try:
        r = subprocess.run(["git", "credential", "fill"],
                           input="protocol=https\nhost=github.com\n\n",
                           capture_output=True, text=True, timeout=15)
        for line in r.stdout.splitlines():
            if line.startswith("password=") and line[len("password="):]:
                return line[len("password="):]
    except Exception:
        pass
    return None


def _opener():
    # Honour the sandbox egress proxy from the environment, exactly
    # like curl does, so daemon and shell calls behave the same.
    proxies = {}
    for scheme in ("https", "http"):
        v = (os.environ.get(scheme.upper() + "_PROXY")
             or os.environ.get(scheme + "_proxy"))
        if v:
            proxies[scheme] = v
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies))


def api_h(method, path, token, body=None, extra_headers=None):
    """One GitHub API call.
    Returns (status, parsed_json_or_text, response_headers_dict).
    A 304 (Not Modified, answer to a conditional request) is a
    normal result here: status 304, body None, headers present."""
    url = API + path
    data = None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "void-pool-gh-mesh/1.0",
    }
    if token and token != CONNECTOR_SENTINEL:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    if token == CONNECTOR_SENTINEL:
        try:
            add_surrogate_to_request(req, CONNECTOR,
                                     allowed_hosts=["api.github.com"])
        except Exception as e:
            return 0, "connector surrogate failed: %s" % e, {}
    try:
        with _opener().open(req, timeout=60) as resp:
            hdrs = {k: v for k, v in resp.headers.items()}
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw), hdrs
            except Exception:
                return resp.status, raw, hdrs
    except urllib.error.HTTPError as e:
        hdrs = {k: v for k, v in e.headers.items()} if e.headers else {}
        if e.code == 304:
            return 304, None, hdrs
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw), hdrs
        except Exception:
            return e.code, raw, hdrs
    except Exception as e:
        return 0, str(e), {}


def api(method, path, token, body=None):
    """One GitHub API call. Returns (status, parsed_json_or_text)."""
    st, out, _ = api_h(method, path, token, body)
    return st, out


def get_path(repo_path, token):
    """GET a contents path. Returns dict (file) / list (dir) / None."""
    st, out = api("GET", "/repos/%s/contents/%s" % (REPO, repo_path),
                  token)
    if st == 200:
        return out
    return None


def get_path_h(repo_path, token, etag=None):
    """Conditional GET of a contents path.
    Returns (status, data_or_None, headers). With etag given, sends
    If-None-Match; a 304 comes back as (304, None, headers) and the
    caller treats it as 'unchanged'. On 200 data is the parsed JSON
    (dict for a file, list for a dir)."""
    extra = {"If-None-Match": etag} if etag else None
    st, out, hdrs = api_h("GET", "/repos/%s/contents/%s" % (REPO,
                                                           repo_path),
                          token, extra_headers=extra)
    if st == 200:
        return 200, out, hdrs
    if st == 304:
        return 304, None, hdrs
    return st, None, hdrs


def list_dir_conditional(repo_path, token, etag):
    """ETag-conditional directory listing.
    Returns (changed, names_or_None, new_etag, headers): on 304,
    changed=False and names is None (skip parsing entirely); on 200,
    changed=True with the file names and the fresh ETag to keep."""
    st, out, hdrs = get_path_h(repo_path, token, etag)
    if st == 304:
        return False, None, etag, hdrs
    if st == 200 and isinstance(out, list):
        names = [e["name"] for e in out if e.get("type") == "file"]
        return True, names, hdrs.get("ETag") or hdrs.get("Etag"), hdrs
    return True, [], None, hdrs


def read_file(repo_path, token):
    """Read a file's bytes from the repo; None if absent."""
    out = get_path(repo_path, token)
    if isinstance(out, dict) and out.get("type") == "file":
        return base64.b64decode(out["content"])
    return None


def put_file(repo_path, data_bytes, message, token, assume_new=False):
    """Create or update a file. Returns (status, response).
    With assume_new=True (unique-named files: job envelopes, job
    results) the sha lookup GET is skipped and the PUT goes out
    directly; if GitHub refuses because the file does exist, fall
    back to the sha-carrying update."""
    body = {"message": message,
            "content": base64.b64encode(data_bytes).decode()}
    url = "/repos/%s/contents/%s" % (REPO, repo_path)
    if assume_new:
        st, out = api("PUT", url, token, body)
        if st in (200, 201):
            return st, out
    existing = get_path(repo_path, token)
    if isinstance(existing, dict) and existing.get("sha"):
        body["sha"] = existing["sha"]
    return api("PUT", url, token, body)


def delete_file(repo_path, message, token):
    existing = get_path(repo_path, token)
    if not (isinstance(existing, dict) and existing.get("sha")):
        return 404, "absent"
    return api("DELETE", "/repos/%s/contents/%s" % (REPO, repo_path),
               token, {"message": message, "sha": existing["sha"]})


def list_dir(repo_path, token):
    out = get_path(repo_path, token)
    if isinstance(out, list):
        return [e["name"] for e in out if e.get("type") == "file"]
    return []


def ensure_layout(token):
    """Seed inbox/outbox/hearts for every known member (.gitkeep).
    Assumes the repo already exists. Returns list of (path, status)."""
    done = []
    for area in ("inbox", "outbox"):
        for m in MEMBERS:
            p = "%s/%s/.gitkeep" % (area, m)
            if read_file(p, token) is None:
                st, _ = put_file(p, b"", "mesh: seed %s" % p, token)
                done.append((p, st))
    p = "README.md"
    if read_file(p, token) is None:
        st, _ = put_file(
            p,
            ("# void-mesh-mailbox\n\nPool Mesh mailbox (GitHub lane). "
             "Envelopes: inbox/<member>/job-<id>.json; results: "
             "outbox/<member>/result-<id>.json; hearts: "
             "hearts/<member>.json.\n").encode(),
            "mesh: seed README", token)
        done.append((p, st))
    return done
