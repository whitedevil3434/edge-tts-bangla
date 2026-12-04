#!/usr/bin/env python3
"""VOID pool — member node, kit v4.1 (Ably transport).

Joins the pool over Ably (no door, no POOL_URLS, no GitHub token):

  register   channel pool-join: publish "register", await
             "register-result" with the matching req id. The first
             register carries the one-time invite code from
             POOL_INVITE_CODE; every later (re)connect re-registers
             code-less as the session refresh. If the socket wait
             times out — or the relay disconnects mid-wait, the
             WSClosed / resume-failure (80023) case where the
             registrar's reply is published but never delivered
             live — the wait falls back to REST history on
             pool-join and recovers the result from there (v4.1).
  presence   channel pool-presence: enter with
             {"member","kinds","node":"ably-kit","v":4}.
  jobs       channel pool-jobs:<member>: publish "accepted" to
             pool-results:<from>, fulfil, publish "result" to
             pool-results:<from>. Dedupe by job id is persisted.
  history    on (re)connect, REST history of pool-jobs:<member>
             back to processed_until_ms - 5000 (first run:
             now - 120000) is replayed through the same handler
             (Ably resume does not replay outage traffic).

Identity: a member key is generated on first run into
<state_dir>/member_key.txt (mode 0600). It NEVER leaves this
machine; only its SHA-256 fingerprint (key_fp) is sent.

Config (environment):
  POOL_MEMBER              required member name (clientId)
  ABLY_KEY_FILE            default: ably.key beside this script,
                           else ~/.void-pool-member/ably.key
  POOL_INVITE_CODE         optional; used once, first register
  POOL_COMPUTE_ABLY        ="1" advertises + fulfils compute
  POOL_MEMBER_DELAY_S      test hook, default 0: sleep this many
                           seconds before fulfilling each job
  POOL_REGISTER_WAIT_S     test hook, default REGISTER_TIMEOUT_S:
                           cap the register socket wait at this
                           many seconds before the history fallback
                           takes over (0 = fallback must carry it)
  MEMBER_STATE_DIR         default ~/.void-pool-member
  MEMBER_GATEWAY_KEY_FILE  optional; the member's OWN local
                           gateway house key. If absent (or the
                           gateway does not answer), the gateway
                           kinds are not advertised.

Kinds: gateway kinds ["chat","image","voice","video"] only if a
local gateway key is configured AND 127.0.0.1:8323 answers;
"stt" only if `import stt_engine` succeeds from the script dir;
"compute" only if POOL_COMPUTE_ABLY=1.

Logging: stdout, timestamps, ids/kinds only — never keys, never
audio bodies. Stdlib only.
"""

import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from ably_relay import AblyRelay  # noqa: E402
import pool_compute_types  # noqa: E402

GATEWAY = "http://127.0.0.1:8323"
GW_PATHS = {"voice": "/speak", "image": "/image",
            "chat": "/chat", "video": "/video-local"}
MAX_FILE_BYTES = 45000
HISTORY_LIMIT = 100
REGISTER_TIMEOUT_S = 30.0
REGISTER_HISTORY_FALLBACK_S = 30.0
REGISTER_HISTORY_POLL_S = 4.0

# Loopback must never go through the egress proxy.
_gw_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# REST history goes out through the proxy (env vars), like the stack.
_rest_opener = urllib.request.build_opener()


def log(msg):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg),
          flush=True)


def now_ms():
    return int(time.time() * 1000)


# ----------------------------------------------------------------------
# Config / identity / state
# ----------------------------------------------------------------------
def resolve_ably_key_file():
    env = os.environ.get("ABLY_KEY_FILE")
    if env:
        return env
    beside = os.path.join(HERE, "ably.key")
    if os.path.exists(beside):
        return beside
    return os.path.expanduser("~/.void-pool-member/ably.key")


class Member:
    def __init__(self):
        self.member = os.environ.get("POOL_MEMBER", "").strip()
        if not self.member:
            raise SystemExit("POOL_MEMBER is required (member name)")
        self.state_dir = os.path.expanduser(
            os.environ.get("MEMBER_STATE_DIR") or "~/.void-pool-member")
        os.makedirs(self.state_dir, exist_ok=True)
        self.ably_key_file = resolve_ably_key_file()
        self.invite_code = os.environ.get("POOL_INVITE_CODE") or None
        self.compute_enabled = os.environ.get("POOL_COMPUTE_ABLY") == "1"
        try:
            self.delay_s = float(os.environ.get("POOL_MEMBER_DELAY_S")
                                 or 0)
        except ValueError:
            self.delay_s = 0.0
        self.started_ms = now_ms()
        self.key_fp = self._load_or_make_member_key()
        self.state = self._load_state()
        self.kinds = self._detect_kinds()
        self.relay = None
        self._register_waiter = None   # (req, threading.Event, dict)
        self._last_register_req = None
        self._lock = threading.Lock()
        self._first_connect = True
        self._disconnected_at_ms = None

    # -- member key: generated here, never leaves the machine ----------
    def _load_or_make_member_key(self):
        path = os.path.join(self.state_dir, "member_key.txt")
        try:
            with open(path, encoding="utf-8") as f:
                value = f.read().strip()
            if value:
                return hashlib.sha256(value.encode()).hexdigest()
        except OSError:
            pass
        value = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (value + "\n").encode())
        finally:
            os.close(fd)
        log("generated a new member key in %s (fingerprint only "
            "ever leaves this machine)" % path)
        return hashlib.sha256(value.encode()).hexdigest()

    # -- persisted dedupe / registration state --------------------------
    def _state_path(self):
        return os.path.join(self.state_dir, "member_state.json")

    def _load_state(self):
        try:
            with open(self._state_path(), encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            st = {}
        st.setdefault("done_ids", [])
        st.setdefault("processed_until_ms", 0)
        return st

    def _save_state(self):
        try:
            tmp = self._state_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
            os.replace(tmp, self._state_path())
        except OSError as e:
            log("state save failed (non-fatal): %r" % (e,))

    # -- kinds ------------------------------------------------------------
    def _gateway_key(self):
        path = os.environ.get("MEMBER_GATEWAY_KEY_FILE")
        if not path:
            return None
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None

    def _gateway_answers(self):
        try:
            req = urllib.request.Request(GATEWAY + "/health")
            with _gw_opener.open(req, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _detect_kinds(self):
        kinds = []
        self.gateway_key = self._gateway_key()
        if self.gateway_key and self._gateway_answers():
            kinds.extend(["chat", "image", "voice", "video"])
        try:
            import stt_engine  # noqa: F401
            kinds.append("stt")
        except Exception:
            pass
        if self.compute_enabled:
            kinds.append("compute")
        return kinds

    # ------------------------------------------------------------------
    # Relay lifecycle
    # ------------------------------------------------------------------
    def _on_event(self, kind, info):
        if kind == "disconnected":
            self._disconnected_at_ms = now_ms()
            log("relay disconnected; gap tracking started")
        elif kind == "connected":
            log("relay connected (resumed=%s)" % info.get("resumed"))
            # Re-register code-less on every (re)connect EXCEPT the
            # first, whose register is driven by run() so a refusal
            # can exit the process with the registrar's exact words.
            if not self._first_connect:
                try:
                    self._register(invite_code=None)
                except Exception as e:
                    log("session-refresh register failed: %s" % e)
            if self._first_connect:
                if self.state.get("processed_until_ms"):
                    since = self.state["processed_until_ms"] - 5000
                else:
                    since = self.started_ms - 120000
                self._first_connect = False
            elif self._disconnected_at_ms:
                since = self._disconnected_at_ms - 5000
            else:
                return
            threading.Thread(target=self._catchup, args=(since,),
                             daemon=True).start()

    def connect(self):
        self.relay = AblyRelay(self.member,
                               key_file=self.ably_key_file,
                               on_event=self._on_event,
                               log=lambda m: log(m))
        # Subscriptions/attachments are declared BEFORE connect so
        # publishes only ever happen after channels are attached.
        self.relay.attach("pool-join")
        self.relay.subscribe("pool-join", self._on_join_message)
        self.relay.attach("pool-presence", presence=True)
        self.relay.attach("pool-jobs:" + self.member)
        self.relay.subscribe("pool-jobs:" + self.member,
                             self._on_job_message)
        self.relay.connect(timeout=30)

    # ------------------------------------------------------------------
    # Register
    # ------------------------------------------------------------------
    def _on_join_message(self, channel, name, data, raw):
        if name != "register-result":
            return
        try:
            payload = json.loads(data.decode("utf-8"))
        except Exception:
            return
        with self._lock:
            waiter = self._register_waiter
        if waiter and payload.get("req") == waiter[0]:
            waiter[2].update(payload)
            waiter[1].set()

    def _register(self, invite_code):
        req = uuid.uuid4().hex
        self._last_register_req = req
        event = threading.Event()
        holder = {}
        with self._lock:
            self._register_waiter = (req, event, holder)
        body = {"member": self.member, "kinds": self.kinds,
                "key_fp": self.key_fp, "invite_code": invite_code,
                "req": req, "ts": now_ms()}
        published_ms = now_ms()
        self.relay.publish("pool-join",
                           json.dumps(body).encode("utf-8"),
                           name="register")
        # Socket wait, in slices. A relay disconnect mid-wait (the
        # WSClosed / 80023 resume-failure case: the registrar DID
        # answer, but the reply was published while this socket
        # was down and Ably does not replay outage traffic) cuts
        # over to the REST-history fallback early instead of
        # riding out the full timeout on a dead socket.
        wait_s = REGISTER_TIMEOUT_S
        try:
            wait_s = float(os.environ.get("POOL_REGISTER_WAIT_S")
                           or wait_s)
        except ValueError:
            pass
        deadline = time.time() + wait_s
        while not event.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            if event.wait(min(0.5, remaining)):
                break
            disc = self._disconnected_at_ms
            if disc is not None and disc >= published_ms \
                    and time.time() - published_ms / 1000.0 > 5.0:
                log("relay disconnected during register wait; "
                    "falling back to pool-join history")
                break
        if not event.is_set():
            found = self._register_result_from_history(req)
            if found is not None:
                holder.update(found)
                event.set()
        with self._lock:
            self._register_waiter = None
        if not event.is_set():
            raise RuntimeError(
                "register timed out after %ds (no register-result "
                "for req %s)" % (REGISTER_TIMEOUT_S, req))
        return holder

    def _register_result_from_history(self, req):
        """REST-history fallback for the register wait: poll the
        pool-join history for the "register-result" carrying our
        req id and return its payload, or None after
        REGISTER_HISTORY_FALLBACK_S of polling. Auth is the join
        key with split Basic + the clientId query param, exactly
        like _catchup. Needed because a result published during
        a socket outage (or a failed resume) is never delivered
        live, yet sits in channel history."""
        try:
            with open(self.ably_key_file, encoding="utf-8") as f:
                key = f.read().strip()
        except OSError as e:
            log("register history fallback: key unreadable (%r)"
                % (e,))
            return None
        base = ("https://rest.ably.io/channels/%s/history"
                "?direction=backwards&limit=%d&clientId=%s"
                % (urllib.parse.quote("pool-join", safe=""),
                   HISTORY_LIMIT,
                   urllib.parse.quote(self.member, safe="")))
        deadline = time.time() + REGISTER_HISTORY_FALLBACK_S
        while True:
            try:
                url = base
                for _ in range(3):
                    page, nxt = self._history_page(url, key)
                    for it in page:
                        if it.get("name") != "register-result":
                            continue
                        data = it.get("data")
                        if it.get("encoding") == "base64" \
                                and isinstance(data, str):
                            data = base64.b64decode(data)
                        elif isinstance(data, str):
                            data = data.encode()
                        if not data:
                            continue
                        try:
                            payload = json.loads(
                                data.decode("utf-8"))
                        except Exception:
                            continue
                        if payload.get("req") == req:
                            log("register-result for req %s "
                                "recovered from pool-join history"
                                % req)
                            return payload
                    if not nxt or len(page) < HISTORY_LIMIT:
                        break
                    url = urllib.parse.urljoin(
                        "https://rest.ably.io", nxt)
            except Exception as e:
                log("register history fallback poll failed: %r"
                    % (e,))
            if time.time() >= deadline:
                return None
            time.sleep(REGISTER_HISTORY_POLL_S)

    def register_first(self):
        """First register of this process. Returns the result dict;
        on refusal the caller prints the exact error and exits 1."""
        result = self._register(invite_code=self.invite_code)
        if result.get("ok"):
            self.state["member"] = self.member
            self.state["via_invite"] = bool(self.invite_code)
            self.state["registered_at"] = result.get("registered_at") \
                or now_ms()
            self._save_state()
            log("registered as %s (kinds=%s, via_invite=%s)"
                % (self.member, ",".join(self.kinds),
                   self.state["via_invite"]))
        return result

    def enter_presence(self):
        self.relay.presence_enter(
            "pool-presence",
            {"member": self.member, "kinds": self.kinds,
             "node": "ably-kit", "v": 4})
        log("presence entered on pool-presence as %s" % self.member)

    # ------------------------------------------------------------------
    # History catch-up (same pattern as ably_bridge.py)
    # ------------------------------------------------------------------
    def _history_page(self, url, key):
        req = urllib.request.Request(
            url, headers={"Authorization": "Basic " + base64.b64encode(
                key.encode()).decode()})
        with _rest_opener.open(req, timeout=30) as resp:
            items = json.loads(resp.read().decode("utf-8"))
            link = resp.headers.get("Link") or ""
            nxt = None
            for part in link.split(","):
                if 'rel="next"' in part:
                    nxt = part.split(";")[0].strip().strip("<>")
            return items, nxt

    def _catchup(self, since_ms):
        channel = "pool-jobs:" + self.member
        try:
            with open(self.ably_key_file, encoding="utf-8") as f:
                key = f.read().strip()
            url = ("https://rest.ably.io/channels/%s/history"
                   "?direction=backwards&limit=%d&clientId=%s"
                   % (urllib.parse.quote(channel, safe=""),
                      HISTORY_LIMIT,
                      urllib.parse.quote(self.member, safe="")))
            items = []
            for _ in range(5):
                page, nxt = self._history_page(url, key)
                items.extend(page)
                if not nxt or len(page) < HISTORY_LIMIT:
                    break
                url = urllib.parse.urljoin("https://rest.ably.io", nxt)
            fresh = [it for it in items
                     if (it.get("timestamp") or 0) > since_ms]
            # Sort by the Ably message serial, NOT timestamp (burst
            # messages share a millisecond; serial is monotonic).
            fresh.sort(key=lambda it: (it.get("serial")
                                       or "%020d" % (it.get("timestamp")
                                                     or 0)))
            replayed = 0
            for it in fresh:
                data = it.get("data")
                if it.get("encoding") == "base64" \
                        and isinstance(data, str):
                    data = base64.b64decode(data)
                elif isinstance(data, str):
                    data = data.encode()
                elif data is None:
                    data = b""
                self._handle_job(channel, it.get("name"), data, it)
                replayed += 1
            if replayed:
                log("history catch-up: replayed %d message(s) since %d"
                    % (replayed, since_ms))
        except Exception as e:
            log("history catch-up failed: %r" % (e,))

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def _on_job_message(self, channel, name, data, raw):
        self._handle_job(channel, name, data, raw)

    def _handle_job(self, channel, name, data, raw):
        if name != "job":
            return
        try:
            job = json.loads(data.decode("utf-8"))
        except Exception:
            log("job message was not JSON; ignored")
            return
        jid = job.get("id")
        if not jid:
            return
        ts = (raw or {}).get("timestamp")
        if ts:
            with self._lock:
                if int(ts) > int(self.state.get("processed_until_ms")
                                  or 0):
                    self.state["processed_until_ms"] = int(ts)
        with self._lock:
            if jid in self.state["done_ids"]:
                log("job %s already done; dedupe skip" % jid)
                self._save_state()
                return
        threading.Thread(target=self._work_job, args=(job,),
                         daemon=True).start()

    def _publish_json(self, channel, name, obj):
        # Publishes flush only on attached channels: attach first
        # (results channels are per-sender and dynamic).
        try:
            self.relay.attach(channel)
        except Exception:
            pass
        self.relay.publish(channel, json.dumps(obj).encode("utf-8"),
                           name=name)

    def _work_job(self, job):
        jid = job.get("id")
        kind = job.get("kind")
        sender = job.get("from") or job.get("consumer")
        started = time.time()
        if self.delay_s:
            time.sleep(self.delay_s)
        if sender:
            self._publish_json("pool-results:" + str(sender),
                               "accepted",
                               {"id": jid, "by": self.member,
                                "ts": now_ms()})
        ok, result, error = True, None, None
        try:
            result = self._fulfil(job)
        except Exception as e:
            ok, error = False, str(e)[:300]
        ms = int((time.time() - started) * 1000)
        with self._lock:
            self.state["done_ids"] = (
                self.state["done_ids"] + [jid])[-500:]
            self._save_state()
        if sender:
            self._publish_json("pool-results:" + str(sender), "result",
                               {"id": jid, "by": self.member, "ok": ok,
                                "ms": ms, "result": result,
                                "error": error})
        log("job %s kind=%s %s (%d ms)"
            % (jid, kind, "done" if ok else "FAILED: " + str(error),
               ms))

    def _fulfil(self, job):
        kind = job.get("kind")
        if kind in GW_PATHS:
            return self._fulfil_gateway(job)
        if kind == "stt":
            return self._fulfil_stt(job)
        if kind == "compute":
            return self._fulfil_compute(job)
        raise RuntimeError("unsupported kind: %s (no handler on this "
                           "node)" % kind)

    # -- gateway kinds ----------------------------------------------------
    def _gw_req(self, method, path, body=None, timeout=120):
        headers = {"X-Voice-Key": self.gateway_key}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(GATEWAY + path, data=data,
                                     method=method, headers=headers)
        try:
            with _gw_opener.open(req, timeout=timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def _fulfil_gateway(self, job):
        kind = job["kind"]
        body = {k: v for k, v in job.items()
                if k not in ("id", "kind", "from", "consumer")}
        st, _, raw = self._gw_req("POST", GW_PATHS[kind], body)
        if st != 200:
            raise RuntimeError("local submit %s: %s"
                               % (st, raw[:150]))
        lid = json.loads(raw)["job"]
        deadline = time.time() + (900 if kind == "video" else 420)
        rec = None
        while time.time() < deadline:
            time.sleep(1 if kind == "chat" else 3)
            st, _, raw = self._gw_req("GET", "/jobs/" + lid)
            rec = json.loads(raw)
            if rec.get("status") in ("done", "error"):
                break
        if not rec or rec.get("status") != "done":
            raise RuntimeError("local job %s: %s"
                               % (lid, (rec or {}).get("error",
                                                       "timeout")))
        if kind == "chat":
            return {"reply": rec.get("reply"),
                    "model": rec.get("model")}
        if kind == "video":
            v = rec.get("video")
            if v and v.startswith("http"):
                return {"url": v}
            if v:
                return self._fetch_file(v, None)
            raise RuntimeError("local job has no video")
        field = "audio" if kind == "voice" else "image"
        path = rec.get(field)
        if not path:
            raise RuntimeError("local job has no file")
        if path.startswith("http"):
            return {"url": path}
        return self._fetch_file(
            path, "audio_b64" if kind == "voice" else "image_b64")

    def _fetch_file(self, path, b64_field):
        st, _, data = self._gw_req("GET", path)
        if st != 200:
            raise RuntimeError("local file fetch failed: %s %s"
                               % (path, st))
        if len(data) <= MAX_FILE_BYTES and b64_field:
            return {b64_field: base64.b64encode(data).decode("ascii")}
        return {"file_too_large": True, "bytes": len(data),
                "local_ref": path}

    # -- stt (mirrors pool_node.fulfill_stt) ------------------------------
    def _fulfil_stt(self, job):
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
                    raise RuntimeError("audio_b64 decoded to zero bytes")
            else:
                url = job.get("url") or job.get("audio_url") \
                    or job.get("audio")
                if not url or not str(url).startswith("http"):
                    raise RuntimeError(
                        "stt job carries neither audio_b64 nor an "
                        "audio URL")
                req = urllib.request.Request(str(url))
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read()
                tail = str(url).split("?")[0].rsplit(".", 1)
                if len(tail) == 2 \
                        and all(c.isalnum() for c in tail[1]) \
                        and 2 <= len(tail[1]) <= 5:
                    fmt = tail[1].lower()
            fd, path = tempfile.mkstemp(prefix="memberstt-",
                                        suffix="." + fmt)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            import stt_engine
            res = stt_engine.transcribe(path, job.get("lang", "bn"))
            text = (res.get("text") or "").strip()
            if not text:
                raise RuntimeError("empty transcript")
            return {"transcript": text, "text": text,
                    "model": res.get("model"),
                    "engine": res.get("engine"),
                    "stt_ms": res.get("stt_ms"),
                    "lang": res.get("lang")}
        except Exception as e:
            raise RuntimeError("stt failed: %s" % str(e)[:260])
        finally:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass

    # -- compute ------------------------------------------------------------
    def _fulfil_compute(self, job):
        job_type = job.get("compute_type") or job.get("job_type")
        text = job.get("text") or ""
        try:
            result = pool_compute_types.run_compute(job_type, text)
        except pool_compute_types.ComputeRefused as e:
            raise RuntimeError(str(e))
        return {"compute_type": job_type, "result": result}

    # ------------------------------------------------------------------
    def run(self):
        self.connect()
        result = self.register_first()
        if not result.get("ok"):
            # The registrar's exact words (door-mirrored strings).
            print(result.get("error") or "register refused",
                  flush=True)
            return 1
        self.enter_presence()
        log("member node live: %s kinds=%s"
            % (self.member, ",".join(self.kinds)))
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        finally:
            self.relay.close()
        return 0


if __name__ == "__main__":
    sys.exit(Member().run())
