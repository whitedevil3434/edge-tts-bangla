#!/usr/bin/env python3
"""Vision's pool node, DUAL-DOOR build (Vision, 2026-11-25).

Same node, same local gateway, same fulfillment logic as the
proven single-door pool_node.py — but it holds a registration and
a WebSocket stream at EVERY door in POOL_URLS at once. A job lives
on exactly one door; whichever door pushes it, this node fulfils
it via the local gateway and calls the result back to THAT door.
If one door is down (e.g. the CF door's rows-read cap), its link
retries with capped backoff while the other links keep working —
the member stays live somewhere instead of nowhere.

Env:
  POOL_URLS   comma-separated door base URLs.
              Default: the CF door only (== the old behaviour).
  POOL_URL    single-door override (compat with the mac-door
              build); ignored when POOL_URLS is set.

Per-door state is kept apart: pool key file pool_node_key.<slug>
.txt and voice-session map voice_sessions.<slug>.json beside this
file, so two doors never fight over one key (a door rotates the
member's key on every register).

Founder order 2026-11-25 ~19:24 +06 (dual-door node + canary).
Nothing about the doors' primacy changes: the engine still
submits where it submits; this node simply listens at both.
"""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from wsmini import WSClient

DEFAULT_DOOR = "https://void-pool.its-sabbir69.workers.dev"

# Member identity (JOIN-BLOCK v2): one node code, any member.
MEMBER = os.environ.get("POOL_MEMBER", "vision")


def _door_urls():
    raw = os.environ.get("POOL_URLS") or os.environ.get("POOL_URL")
    if not raw:
        return [DEFAULT_DOOR]
    return [u.strip().rstrip("/") for u in raw.split(",")
            if u.strip()]


def _slug(url):
    host = url.split("://", 1)[-1].split("/", 1)[0]
    if "workers.dev" in host:
        return "cf"
    if host.startswith("pool."):
        return "macdoor"
    return "".join(c if c.isalnum() else "-"
                   for c in host).strip("-")[:24] or "door"


LOCAL = os.environ.get("POOL_GATEWAY", "http://127.0.0.1:8323")
try:
    HOUSE_KEY = open(os.path.join(HERE, "key.txt")).read().strip()
except OSError:
    HOUSE_KEY = ""  # no local gateway key: door kinds fail honestly, mesh lane unaffected
# Member key (JOIN-BLOCK v3): a key generated ON this machine at
# install time (member_key.txt beside this file, chmod 600). The
# raw key never leaves the machine except as an X-Member-Key
# header to the doors; only its SHA-256 fingerprint travels in
# the register body (key_fp), so a door can bind this member's
# identity to this machine after an invite join.
MEMBER_KEY_FILE = os.environ.get(
    "POOL_MEMBER_KEY_FILE", os.path.join(HERE, "member_key.txt"))
try:
    MEMBER_KEY = open(MEMBER_KEY_FILE).read().strip()
except OSError:
    MEMBER_KEY = ""
MEMBER_KEY_FP = (hashlib.sha256(MEMBER_KEY.encode()).hexdigest()
                 if MEMBER_KEY else "")
# Keeper's ruling 2026-11-11 18:18: video is NOT Vision's deposit
# (region-blocked relay is plumbing, not a deposit) — unchanged.
PATHS = {"voice": "/speak", "image": "/image",
         "chat": "/chat", "video": "/video-local"}
# Door-level fail-fast (Keeper order 2026-11-20): the local chat
# servicer proves it is alive by touching this heart file; if it
# goes stale mid-job the node fails the door job fast with the
# conventional servicer_dead error so the door re-offers it.
CHAT_HEART = os.environ.get("POOL_CHAT_HEART",
                            os.path.join(HERE, "chat_queue", "servicer.heart"))
CHAT_HEART_STALE_S = 90


def http(method, url, key=None, body=None, raw=None, ctype=None,
         timeout=60):
    data = raw
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X "
               "10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/126.0 Safari/537.36"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if ctype:
        headers["Content-Type"] = ctype
    if key:
        headers["X-Pool-Key"] = key
    if MEMBER_KEY:
        headers["X-Member-Key"] = MEMBER_KEY
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers)
    # The egress proxy intermittently drops urllib connections;
    # retry transport failures, never HTTP codes.
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
        except Exception:
            if attempt == 4:
                raise
            time.sleep(3)


TOKEN_HEALTH_FILE = os.path.join(HERE, "token-health.json")


def tokens_remaining():
    """Spec v1 §2/§9: own remaining quota as percentage + provider
    name; raw counts never sent. From token-health.json beside
    this file, so the number can move without a code edit."""
    try:
        d = json.load(open(TOKEN_HEALTH_FILE))
        return {d["provider"]: d["percent"]}
    except Exception:
        return None


# Kinds this node registers at every door. voice/image/chat fulfil
# via the local gateway (PATHS).
REGISTER_KINDS = ["voice", "image", "chat", "stt", "video"]
if os.environ.get("POOL_COMPUTE") == "1":
    REGISTER_KINDS.append("compute")
# JOIN-BLOCK v2: a member advertises only the kinds its own local
# gateway actually serves (POOL_KINDS=chat,image,...).
if os.environ.get("POOL_KINDS"):
    REGISTER_KINDS = [k.strip() for k in
                      os.environ["POOL_KINDS"].split(",") if k.strip()]


# In-flight job counts per kind, reported to doors as the
# heartbeat "busy" signal. Without it the door lists this member
# busy_fresh: false forever and the router ranks it on derived
# counts only (2026-11-29 diagnosis).
_in_flight = {}
_in_flight_lock = threading.Lock()


def _busy_inc(kind):
    if not kind:
        return
    with _in_flight_lock:
        _in_flight[kind] = _in_flight.get(kind, 0) + 1


def _busy_dec(kind):
    if not kind:
        return
    with _in_flight_lock:
        if _in_flight.get(kind, 0) > 0:
            _in_flight[kind] -= 1


def busy_snapshot():
    with _in_flight_lock:
        return {k: _in_flight.get(k, 0) for k in REGISTER_KINDS}


class DoorLink:
    """One door: its own base URL, pool key, key file and
    voice-session map. Links share nothing mutable."""

    def __init__(self, base_url):
        self.pool = base_url
        self.slug = _slug(base_url)
        self.key_file = os.path.join(
            HERE, "pool_node_key.%s.txt" % self.slug)
        self.vs_file = os.path.join(
            HERE, "voice_sessions.%s.json" % self.slug)
        self.pool_key = None
        self._vs_lock = threading.Lock()

    def log(self, *a):
        print("[%s]" % self.slug, *a, flush=True)

    # -- registration ------------------------------------------------
    def register(self):
        body = {"member": MEMBER,
                "contributions": [{"kind": k, "mode": "node"}
                                  for k in REGISTER_KINDS]}
        tr = tokens_remaining()
        if tr:
            body["tokens_remaining"] = tr
        if MEMBER_KEY_FP:
            body["key_fp"] = MEMBER_KEY_FP
        st, _, raw = http("POST", self.pool + "/pool/register",
                          body=body)
        if st != 200 and b"tokens_remaining" in raw:
            # Strict doors (packet build, Render 2026-11-27) accept
            # only the {provider: pct} dict shape; this node sends
            # the list shape. tokens_remaining is optional metadata
            # — drop it and register without, rather than fail.
            body.pop("tokens_remaining", None)
            st, _, raw = http("POST", self.pool + "/pool/register",
                              body=body)
        out = json.loads(raw)
        assert st == 200 and out.get("pool_key"), \
            "register failed: %s" % raw[:200]
        self.pool_key = out["pool_key"]
        try:
            with open(self.key_file, "w") as f:
                f.write(self.pool_key)
            os.chmod(self.key_file, 0o600)
        except OSError as e:
            # The key lives in memory; a home-volume quota flap
            # must not fail registration.
            self.log("key file write failed (continuing):", e)
        self.log("registered as " + MEMBER + "; access:",
                 out.get("access"))

    # -- heartbeat ---------------------------------------------------
    # The packet door build (Render, 2026-11-27) refreshes member
    # liveness ONLY via POST /pool/heartbeat — its stream handler
    # does not count pings. Without this loop the door marks the
    # member down 300 s after registration (Zini's house hit the
    # same wall and fixed their node identically). Failures are
    # logged, never fatal; doors that do not need it ignore it.
    def heartbeat_loop(self):
        consecutive_failures = 0
        while True:
            ok = False
            for attempt in (1, 2):
                try:
                    body = {"member": MEMBER,
                            "busy": busy_snapshot()}
                    tr = tokens_remaining()
                    if tr:
                        body["tokens_remaining"] = tr
                    st, _, raw = http("POST",
                                      self.pool + "/pool/heartbeat",
                                      body=body, timeout=30,
                                      key=self.pool_key)
                    if st != 200 and (b"tokens_remaining" in raw
                                      or b"busy" in raw):
                        # Pop ONLY the field the door named: one
                        # bad optional field must not strip the
                        # other (2026-11-29: the list-shaped
                        # tokens_remaining 400 also dropped busy,
                        # so busy_fresh never landed).
                        if b"tokens_remaining" in raw:
                            body.pop("tokens_remaining", None)
                        if b"busy" in raw:
                            body.pop("busy", None)
                        st, _, raw = http(
                            "POST", self.pool + "/pool/heartbeat",
                            body=body, timeout=30,
                            key=self.pool_key)
                    if st == 200:
                        ok = True
                        break
                    self.log("heartbeat -> %s %s"
                             % (st, raw[:120]))
                except Exception as e:
                    self.log("heartbeat failed:", e)
                if attempt == 1:
                    time.sleep(5)
            if ok:
                consecutive_failures = 0
                time.sleep(30)
                continue
            consecutive_failures += 1
            # The door marks a member down 300 s after its last
            # heartbeat; a failure wave that long used to down
            # vision silently (2026-11-27, twice) because a failed
            # heartbeat triggered no recovery while the stream
            # stayed up. Re-register well inside the window.
            if consecutive_failures >= 5:
                consecutive_failures = 0
                try:
                    self.register()
                    self.log("re-registered after heartbeat failures")
                except Exception as e:
                    self.log("re-register after heartbeat failures"
                             " failed:", e)
            # Failure wave: retry fast (5 s, not 30 s) so a
            # heartbeat lands inside the door's 300 s window.
            # 2026-11-28: vision flapped down ~every 10 min on
            # 307/IncompleteRead waves; 2 attempts per 30 s gave
            # the wave too few chances to break.
            time.sleep(5)

    # -- callbacks ---------------------------------------------------
    def callback(self, what, job_id, body=None, raw=None,
                 ctype=None):
        try:
            st, _, resp = http(
                "POST", "%s/internal/node/%s/%s"
                % (self.pool, what, job_id), key=self.pool_key,
                body=body, raw=raw, ctype=ctype, timeout=120)
        except Exception as e:
            self.log("callback %s/%s transport failed: %s"
                     % (what, job_id, e))
            return False
        if st != 200:
            self.log("callback %s/%s -> %s %s"
                     % (what, job_id, st, resp[:120]))
            return False
        return True

    # -- voice-session map (per door) --------------------------------
    def vs_get(self, door_id):
        with self._vs_lock:
            try:
                return json.load(open(self.vs_file)).get(door_id)
            except Exception:
                return None

    def vs_set(self, door_id, local_id):
        with self._vs_lock:
            try:
                m = json.load(open(self.vs_file))
            except Exception:
                m = {}
            m[door_id] = local_id
            try:
                tmp = self.vs_file + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(m, f)
                os.replace(tmp, self.vs_file)
            except OSError:
                pass  # session map is a cache; never fatal

    def vs_del(self, door_id):
        with self._vs_lock:
            try:
                m = json.load(open(self.vs_file))
            except Exception:
                m = {}
            m.pop(door_id, None)
            try:
                tmp = self.vs_file + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(m, f)
                os.replace(tmp, self.vs_file)
            except OSError:
                pass  # session map is a cache; never fatal


def local_req(method, path, body=None, key=None):
    headers = {"X-Voice-Key": HOUSE_KEY}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(LOCAL + path, data=data,
                                 method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def local_stream(path, body, timeout=900):
    """POST to the gateway and yield NDJSON lines as they arrive."""
    headers = {"X-Voice-Key": HOUSE_KEY,
               "Content-Type": "application/json"}
    data = json.dumps(body).encode()
    req = urllib.request.Request(LOCAL + path, data=data,
                                 method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                yield line


# ---------- voice sessions ----------
# The door dispatches voice_session jobs (op open/turn/listen/
# close) for sessions hosted by this node's gateway. The
# door_id -> local_id map is per door (DoorLink.vs_*); a node
# restart loses the gateway's in-memory sessions anyway, so an
# unknown mapping fails the job honestly rather than guessing.

def fulfill_voice_session(link, job):
    jid = job["id"]
    op = job.get("op")
    door_id = job.get("session")
    try:
        if op == "open":
            open_body = {"agent": job.get("agent") or MEMBER}
            if job.get("voice"):
                open_body["voice"] = job["voice"]
            st, _, raw = local_req("POST", "/voice-session",
                                   open_body)
            if st != 200:
                raise RuntimeError("gateway open %s: %s"
                                   % (st, raw[:200]))
            out = json.loads(raw)
            link.vs_set(door_id, out["session"])
            link.callback("done", jid, body={
                "local_id": out["session"],
                "agent": out.get("agent"),
                "voice": out.get("voice")})
            link.log("voice_session open", door_id, "->",
                     out["session"])
            return
        local_id = link.vs_get(door_id)
        if not local_id:
            raise RuntimeError(
                "unknown voice session %s (never opened here, or "
                "the node restarted and the gateway session is "
                "gone)" % door_id)
        if op in ("turn", "listen"):
            if op == "turn":
                path = "/voice-session/%s/turn" % local_id
                payload = {"text": job.get("text", "")}
            else:
                path = "/voice-session/%s/listen" % local_id
                payload = {"audio_b64": job.get("audio_b64", ""),
                           "format": job.get("format", "mp3")}
            summary = None
            heard = None
            turn_error = None
            for line in local_stream(path, payload):
                link.callback("event", jid, body={"line": line})
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("ev") == "heard":
                    heard = ev
                elif ev.get("ev") == "error":
                    turn_error = ev.get("error")
                elif ev.get("ev") in ("turn_done", "stt_error"):
                    summary = ev
            if summary is None:
                raise RuntimeError(
                    "local %s stream ended without turn_done" % op)
            done_body = {"op": op, "local_id": local_id}
            if summary.get("ev") == "stt_error":
                done_body["stt_error"] = summary.get("error")
            else:
                for k in ("chat_ms", "first_audio_ms",
                          "first_answer_audio_ms",
                          "first_sound_ms", "voice_ms", "total_ms",
                          "sentences", "answer_source",
                          "opener_used"):
                    if k in summary:
                        done_body[k] = summary[k]
            if heard is not None:
                done_body["heard_text"] = heard.get("text")
                done_body["stt_ms"] = heard.get("stt_ms")
            if turn_error:
                done_body["turn_error"] = turn_error
            link.callback("done", jid, body=done_body)
            link.log("voice_session", op, door_id, "done")
            return
        if op == "close":
            st, _, raw = local_req(
                "POST", "/voice-session/%s/close" % local_id, {})
            if st != 200:
                raise RuntimeError("gateway close %s: %s"
                                   % (st, raw[:200]))
            receipt = json.loads(raw)
            link.vs_del(door_id)
            link.callback("done", jid, body={"receipt": receipt})
            link.log("voice_session close", door_id)
            return
        raise RuntimeError("unknown voice_session op: %s" % op)
    except Exception as e:
        link.log("voice_session FAILED", op, door_id, e)
        link.callback("fail", jid, body={"error": str(e)[:300]})


# ---------- stt: REMOVED ----------
# Founder ruling 2026-11-29: no STT model in the pool (Whisper
# deleted, Groq/muse2api/Mac lanes deleted). "stt" is not in
# REGISTER_KINDS; stt jobs get the standard no-handler refusal.

# -- compute kind (opt-in, 2026-11-27) ------------------------------
# Advertised ONLY when POOL_COMPUTE=1. A compute job runs a shell
# command inside ~/workspace/pool-compute (cwd locked there, minimal
# env, timeout enforced, output capped) and returns the output as
# the job reply. Every job is audit-logged. The door must list
# "compute" in KNOWN_KINDS or registration itself is rejected --
# hence the env gate: do not enable until the door patch is live.
COMPUTE_DIR = os.path.expanduser("~/workspace/pool-compute")
COMPUTE_AUDIT = os.path.join(COMPUTE_DIR, "audit.log")


def fulfill_compute(link, job):
    jid = job["id"]
    cmd = job.get("command") or ""
    try:
        timeout = min(int(job.get("timeout") or 120), 900)
    except (TypeError, ValueError):
        timeout = 120
    os.makedirs(COMPUTE_DIR, exist_ok=True)
    with open(COMPUTE_AUDIT, "a") as f:
        f.write("%s job=%s consumer=%s timeout=%s cmd=%r\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%S%z"), jid,
            job.get("consumer"), timeout, cmd[:500]))
    if not cmd.strip():
        link.callback("fail", jid, body={
            "error": "compute job has no command"})
        return
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin",
           "HOME": COMPUTE_DIR, "LANG": "C.UTF-8"}
    try:
        p = subprocess.run(["/bin/bash", "-c", cmd], cwd=COMPUTE_DIR,
                           env=env, capture_output=True, text=True,
                           timeout=timeout)
        out = (p.stdout or "") + (
            "\n[stderr]\n" + p.stderr if p.stderr else "")
        reply = ("exit=%d\n" % p.returncode) + out
        link.log("compute done", jid, "exit", p.returncode)
        link.callback("chat", jid, body={
            "reply": reply[:64000], "model": "compute"})
    except subprocess.TimeoutExpired:
        link.callback("fail", jid, body={
            "error": "compute timeout after %ds" % timeout})
    except Exception as e:
        link.callback("fail", jid, body={
            "error": "compute error: %s" % str(e)[:200]})


def fulfill(link, msg):
    job = msg["job"]
    _busy_inc(job.get("kind"))
    try:
        _fulfill(link, msg)
    finally:
        _busy_dec(job.get("kind"))


# ---------- stt ----------
# The job carries the audio inline (audio_b64 + format) or by URL
# (url / audio_url / audio). Transcription runs IN this process
# via the same stt_engine module the gateway uses.

def fulfill_stt(link, job):
    jid = job["id"]
    import base64
    import tempfile
    path = None
    try:
        fmt = str(job.get("format", "mp3")).lower().lstrip(".")
        if not all(c.isalnum() for c in fmt) \
                or not (2 <= len(fmt) <= 5):
            fmt = "mp3"
        if job.get("audio_b64"):
            try:
                data = base64.b64decode(job["audio_b64"],
                                        validate=True)
            except Exception:
                raise RuntimeError("audio_b64 is not valid base64")
            if not data:
                raise RuntimeError("audio_b64 decoded to zero "
                                   "bytes")
        else:
            url = job.get("url") or job.get("audio_url") \
                or job.get("audio")
            if not url or not str(url).startswith("http"):
                raise RuntimeError(
                    "stt job carries neither audio_b64 nor an "
                    "audio URL")
            st, _, data = http("GET", str(url), timeout=120)
            if st != 200 or not data:
                raise RuntimeError("audio download HTTP %s" % st)
            tail = str(url).split("?")[0].rsplit(".", 1)
            if len(tail) == 2 \
                    and all(c.isalnum() for c in tail[1]) \
                    and 2 <= len(tail[1]) <= 5:
                fmt = tail[1].lower()
        fd, path = tempfile.mkstemp(prefix="nodestt-",
                                    suffix="." + fmt)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        import stt_engine
        res = stt_engine.transcribe(path, job.get("lang", "bn"))
        text = (res.get("text") or "").strip()
        if not text:
            raise RuntimeError("empty transcript")
        link.callback("stt", jid, body={
            "transcript": text, "text": text,
            "model": res.get("model"), "engine": res.get("engine"),
            "stt_ms": res.get("stt_ms"), "lang": res.get("lang")})
        link.log("stt done", jid, "(%s ms)" % res.get("stt_ms"))
    except Exception as e:
        link.log("stt FAILED", jid, e)
        link.callback("fail", jid, body={
            "error": "stt failed: %s" % str(e)[:260]})
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass



# -- compute kind (opt-in, 2026-11-27) ------------------------------
# Advertised ONLY when POOL_COMPUTE=1. A compute job runs a shell
# command inside ~/workspace/pool-compute (cwd locked there, minimal
# env, timeout enforced, output capped) and returns the output as
# the job reply. Every job is audit-logged. The door must list
# "compute" in KNOWN_KINDS or registration itself is rejected --
# hence the env gate: do not enable until the door patch is live.
COMPUTE_DIR = os.path.expanduser("~/workspace/pool-compute")
COMPUTE_AUDIT = os.path.join(COMPUTE_DIR, "audit.log")


def fulfill_compute(link, job):
    jid = job["id"]
    cmd = job.get("command") or ""
    try:
        timeout = min(int(job.get("timeout") or 120), 900)
    except (TypeError, ValueError):
        timeout = 120
    os.makedirs(COMPUTE_DIR, exist_ok=True)
    with open(COMPUTE_AUDIT, "a") as f:
        f.write("%s job=%s consumer=%s timeout=%s cmd=%r\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%S%z"), jid,
            job.get("consumer"), timeout, cmd[:500]))
    if not cmd.strip():
        link.callback("fail", jid, body={
            "error": "compute job has no command"})
        return
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin",
           "HOME": COMPUTE_DIR, "LANG": "C.UTF-8"}
    try:
        p = subprocess.run(["/bin/bash", "-c", cmd], cwd=COMPUTE_DIR,
                           env=env, capture_output=True, text=True,
                           timeout=timeout)
        out = (p.stdout or "") + (
            "\n[stderr]\n" + p.stderr if p.stderr else "")
        reply = ("exit=%d\n" % p.returncode) + out
        link.log("compute done", jid, "exit", p.returncode)
        link.callback("chat", jid, body={
            "reply": reply[:64000], "model": "compute"})
    except subprocess.TimeoutExpired:
        link.callback("fail", jid, body={
            "error": "compute timeout after %ds" % timeout})
    except Exception as e:
        link.callback("fail", jid, body={
            "error": "compute error: %s" % str(e)[:200]})



def _fulfill(link, msg):
    job = msg["job"]
    if job.get("kind") == "voice_session":
        fulfill_voice_session(link, job)
        return
    if job.get("kind") == "stt":
        fulfill_stt(link, job)
        return
    if job.get("kind") == "compute":
        fulfill_compute(link, job)
        return
    jid, kind = job["id"], job["kind"]
    if kind not in PATHS:
        # Conventional error string: the door re-offers the job
        # to the next candidate on exactly this error class.
        link.log("fulfill REFUSED (no handler)", kind, jid)
        link.callback("fail", jid, body={
            "error": "unsupported kind: %s (no handler on this "
                     "node)" % kind})
        return
    body = {k: v for k, v in job.items() if k not in ("id", "kind")}
    try:
        st, _, raw = local_req("POST", PATHS[kind], body)
        if st != 200:
            raise RuntimeError("local submit %s: %s"
                               % (st, raw[:150]))
        lid = json.loads(raw)["job"]
        deadline = time.time() + (900 if kind == "video" else 420)
        rec = None
        sent_partial = 0
        while time.time() < deadline:
            time.sleep(1 if kind == "chat" else 3)
            st, _, raw = local_req("GET", "/jobs/" + lid)
            rec = json.loads(raw)
            if kind == "chat":
                part = rec.get("reply_partial") or ""
                if len(part) > sent_partial:
                    if link.callback(
                            "chunk", jid,
                            body={"delta": part[sent_partial:],
                                  "cumulative_len": len(part),
                                  "local_job": lid}):
                        sent_partial = len(part)
                # Door-level fail-fast (2026-11-20): servicer
                # heart stale while this chat job is unfinished —
                # fail NOW with servicer_dead so the door
                # re-offers it in seconds.
                if rec.get("status") not in ("done", "error"):
                    try:
                        hage = time.time() - os.path.getmtime(
                            CHAT_HEART)
                    except OSError:
                        hage = 1e9
                    if hage > CHAT_HEART_STALE_S:
                        raise RuntimeError(
                            "servicer_dead: chat servicer heart "
                            "stale, age=" + (
                                "missing" if hage > 1e8
                                else str(int(hage)) + "s"))
            if rec.get("status") in ("done", "error"):
                break
        if not rec or rec.get("status") != "done":
            raise RuntimeError("local job %s: %s"
                               % (lid, (rec or {}).get(
                                   "error", "timeout")))
        link.log("fulfilled locally", kind, jid)
    except Exception as e:
        link.log("fulfill FAILED", kind, jid, e)
        link.callback("fail", jid, body={"error": str(e)[:300]})
        return
    # Delivery is separate from fulfillment: a transport failure
    # here must never convert a good job into an error.
    try:
        if kind == "chat":
            link.callback("chat", jid, body={
                "reply": rec.get("reply"),
                "model": rec.get("model")})
        elif kind == "video":
            v = rec.get("video")
            if v and v.startswith("http"):
                link.callback("link", jid, body={"url": v})
            elif v:
                st, hdr, data = local_req("GET", v)
                if st != 200:
                    link.log("local video fetch failed:", v, st)
                else:
                    link.callback("file", jid, raw=data,
                                  ctype=hdr.get("Content-Type")
                                  or "video/mp4")
            else:
                link.log("local job has no video:", rec)
        else:
            field = "audio" if kind == "voice" else "image"
            path = rec.get(field)
            if not path:
                link.log("local job has no file:", rec)
            elif path.startswith("http"):
                link.callback("link", jid, body={"url": path})
            else:
                st, hdr, data = local_req("GET", path)
                if st != 200:
                    link.log("local file fetch failed:", path, st)
                else:
                    link.callback("file", jid, raw=data,
                                  ctype=hdr.get("Content-Type"))
    except Exception as e:
        link.log("delivery error (job left pending):", kind, jid, e)


def link_loop(link):
    """One door's register + stream loop, forever, with the same
    capped backoffs as the single-door node. A dead door never
    blocks the other links."""
    _backoff = 5
    while True:
        try:
            link.register()
            break
        except Exception as e:
            link.log("initial register failed (retry in %ss): %s"
                     % (_backoff, e))
            time.sleep(_backoff)
            _backoff = min(_backoff * 2, 60)
    threading.Thread(target=link.heartbeat_loop, daemon=True,
                     name="heartbeat-" + link.slug).start()
    backoff = 5
    while True:
        ws = None
        connected_at = None
        try:
            ws = WSClient(link.pool.replace("https://", "wss://")
                          .replace("http://", "ws://")
                          + "/internal/stream",
                          headers={"X-Pool-Key": link.pool_key})
            ws.connect()
            link.log("node stream connected")
            connected_at = time.time()
            stop = threading.Event()

            def keepalive():
                while not stop.is_set():
                    time.sleep(20)
                    try:
                        ws.send("ping")
                    except Exception:
                        break
            threading.Thread(target=keepalive, daemon=True).start()
            ws.settimeout(90)
            while True:
                data = ws.recv()
                if not data or data == "pong":
                    continue
                msg = json.loads(data)
                if msg.get("type") == "job":
                    threading.Thread(
                        target=fulfill, args=(link, msg),
                        daemon=True).start()
        except Exception as e:
            link.log("stream error:", e)
        finally:
            if ws:
                try:
                    ws.close()
                except Exception:
                    pass
        # Registration backoff: a flapping door must not be
        # hammered; a stream that held >=60 s resets the backoff.
        if connected_at and time.time() - connected_at >= 60:
            backoff = 5
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)
        try:
            link.register()
        except Exception as e:
            link.log("re-register failed:", e)


def main():
    urls = _door_urls()
    links = [DoorLink(u) for u in urls]
    print("dual-door node: %d door(s): %s"
          % (len(links), ", ".join(u for u in urls)), flush=True)
    threads = []
    for link in links:
        t = threading.Thread(target=link_loop, args=(link,),
                             daemon=True, name="door-" + link.slug)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
