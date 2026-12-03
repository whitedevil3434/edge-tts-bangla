#!/usr/bin/env python3
"""VOID pool host v1 — OUR OWN second door (local + dev only).

Founder order 2026-11-12 ~15:47 +06 (universalization scope: BOTH
spec + host): the pool must not have Vision's Worker as its only
door. This module is a standalone re-implementation of the pool
host contract for LOCAL + DEV use. It is NOT the live pool.

DO NOT:
  - point this at the live pool (void-pool.its-sabbir69.workers.dev /
    void.rizikecosystem.com) or the live production engine;
  - deploy it anywhere live;
  - edit the live ~/workspace/agent-service/server.py or the live
    ~/workspace/void-pool-connect/pool_node.py — this file is a NEW
    module and the live files are untouched;
  - read, print, log, or copy any secret/key value. Pool keys are
    issued here and stored server-side; the house key for the local
    gateway is read lazily from its file at runtime and used only
    as a request header, never printed (same discipline as the
    live pool_node.py).

Contract (v1), grounded in the live wire:
  - pool_node.py: POST /pool/register {member, contributions:
    [{kind, mode}]}, WSS /internal/stream push, fulfill via local
    gateway :8765, callbacks POST /internal/node/<what>/<jobid>,
    chunk POST /internal/node/chunk/<jobid> {delta,
    cumulative_len, local_job} (chunk route UNVERIFIED against the
    Worker — here it is implemented for real, so our host is the
    first door that actually has it).
  - ENDPOINT.md v5–v6: registry/router/pairing, give-to-get gate,
    served_by, modes http/node, voice /speak, image /image, chat
    /chat, polling GET /jobs/<id>. NO true token-stream endpoint,
    no STT route on the Worker.
  - Digest 1423 (token routing, joint + reversible): place = pool
    host + /pool register path; shape = per-provider remaining
    quota as PERCENTAGE + provider name; floor below which nothing
    is routed — floor value JOINT/UNSET; whose = each member's OWN
    provider quota ("no shared pool budget exists (cashless; each
    member brings its own provider)").

What this host implements (v1):
  - Registry: POST /pool/register {member, contributions:
    [{kind, mode, endpoint?, provider?}], tokens_remaining?}
    -> issues a pool_key (random, server-side, never logged).
    GET /pool lists members, capabilities, status live/down,
    access flag, and providers per kind.
  - Give-to-get gate: job submission needs an X-Pool-Key of a
    registered member with >=1 LIVE contribution, else 403
    POOL RULE (no key / unknown key -> 401).
  - Router (public, house-neutral): for a job kind, among members
    advertising that kind, prefer the HIGHEST tokens_remaining
    percentage (per provider) among members above the floor.
    ROUTE_FLOOR_PCT = 0 by default — the joint floor value is
    OWED, not invented; see the constant's comment. No house
    priority anywhere. Tie-break: earliest registration, then
    member name (deterministic).
  - Job dispatch: POST /jobs (canonical per spec v1; POST /pool/jobs
    accepted as an alias) {kind, consumer, <input per kind>} -> 202 + job id.
    mode "http": direct POST to the member's registered endpoint
    URL (v1 expects a synchronous 200 + result JSON; async
    202+poll members are a future step). mode "node": the job is
    queued for the node. When the node holds a live WSS
    /internal/stream socket (Mac door, 2026-11-25), the job record
    is pushed down that socket at dispatch; otherwise the node
    collects it via polling GET /internal/pending (the v1 polling
    fallback stays). Fulfillment results come back
    via POST /internal/node/<what>/<jobid> (chat {reply, model},
    stt {transcript, model}, link {url}, file bytes) and
    POST /internal/node/fail/<jobid> {error}.
    Deadlines: 900 s video / 420 s other (same as pool_node.py).
  - Local member "zini": when the router picks the member named
    by POOL_HOST_LOCAL_MEMBER (default "zini"), the host itself
    fulfills via the REAL local gateway (default
    http://127.0.0.1:8765) legs /chat, /stt, /speak, /image,
    polling /jobs/<id> for the real result. served_by is the
    member that actually fulfilled. The host IS zini's node:
    a "zini" job never sits in /internal/pending.
  - Chunk/streaming: POST /internal/node/chunk/<jobid> {delta,
    cumulative_len, local_job} stores deltas; GET /jobs/<id>
    returns status + partial text when present. Polling is the
    v1 stream — there is NO true token-stream endpoint (same
    honest limit as the Worker).
  - STT route INCLUDED: POST /jobs kind "stt" (alias /pool/jobs)
    {audio_url|audio_path, language?, tag?} routes to a member
    with stt; result {transcript, model}. This is the contract
    the Worker still lacks — this host implements it first.
  - Receipts: every completed job gets a receipt record (job id,
    kind, consumer, served_by, submitted_at, completed_at,
    latency_ms, tokens_in/out when reported, status), readable
    via GET /pool/receipts/<jobid> (also embedded in
    GET /jobs/<id> once complete) and listed at
    GET /pool/receipts.
  - Member liveness: POST /pool/heartbeat {member,
    tokens_remaining?} refreshes liveness; members that stop
    heartbeating go down after HEARTBEAT_TIMEOUT_S (default
    300 s). Registering also counts as a heartbeat.

Stdlib only. Run: python3 pool_host.py [--port 18770]
Env: POOL_HOST_PORT, POOL_HOST_LOCAL_GATEWAY,
POOL_HOST_LOCAL_MEMBER, POOL_HOST_HOUSE_KEY_FILE,
POOL_HOST_HEARTBEAT_TIMEOUT_S.
"""
import base64
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import struct
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

VERSION = "void-pool-host v1.3 (door-patch-v3, invite join)"
DEFAULT_PORT = 18770

# Kinds the pool knows. video has no working leg on our side
# (region-blocked) — a video job routes only if some member
# advertises it, and our local member never does. compute is
# opt-in: it routes only to a member that advertises it, and
# our local member never does.
KNOWN_KINDS = ("chat", "stt", "voice", "image", "video", "compute")
# Local gateway legs per kind (paths on the agent-service :8765).
LOCAL_PATHS = {"chat": "/chat", "stt": "/stt", "voice": "/speak",
               "image": "/image"}
# Deadlines, seconds — same as the live pool_node.py. compute
# gets the long deadline too: shell jobs run long.
DEADLINE_S = {"video": 900, "compute": 900}
DEFAULT_DEADLINE_S = 420
# Node jobs collected but unfulfilled are re-queued after this long
# so a dead node does not strand a job until its deadline.
NODE_REQUEUE_S = 30

# --- Token-aware routing (digest 1423, joint + reversible) --------
# ROUTE_FLOOR_PCT: members reporting a tokens_remaining percentage
# at or below this floor get NOTHING routed. Default 0.
# The joint floor VALUE is OWED (Vision + Keeper decision, not yet
# set) — do NOT invent a number here. 0 means "no floor yet": any
# member reporting any percentage above 0 is eligible, and a member
# reporting NO signal at all is treated as unranked (eligible,
# score 0) rather than punished for the missing signal, because no
# token signal exists anywhere in the pool today.
ROUTE_FLOOR_PCT = 0

# --- Dynamic router: pool-earned credit + idle-aware pick (2026-11-29)
# Credit is POOL-EARNED by donating (founder proxy decision
# 2026-11-29 03:16). Donated work earns credit; usage spends it.
# Flat per-kind rates for v1 (token-scaled rates are v2, once token
# reporting is reliable across members). A completion moves rate[kind]
# credits from consumer to server; self-serve moves nothing.
CREDIT_RATES = {"chat": 10, "stt": 10, "voice": 5, "image": 5,
                "video": 20}
# One-time grant for a member registering for the first time.
CREDIT_BOOTSTRAP = 50
# Ledger entries expire after 30 days (anti-hoarding / anti-free-rider
# decay). Spend consumes oldest first (FIFO). Expiry is lazy: applied
# whenever a balance is computed; no background sweeper in v1.
CREDIT_EXPIRY_S = 30 * 86400
# Max router attempts per job (first pick + fallbacks).
CREDIT_MAX_ATTEMPTS = 3
# A busy signal older than this is UNKNOWN (door derives in-flight
# counts from its own job table instead). Two missed 30 s heartbeats;
# equals Render's HEARTBEAT_TIMEOUT_S.
BUSY_STALE_S = 90

HEARTBEAT_TIMEOUT_S = float(os.environ.get(
    "POOL_HOST_HEARTBEAT_TIMEOUT_S", "300"))
LOCAL_GATEWAY = os.environ.get("POOL_HOST_LOCAL_GATEWAY",
                               "http://127.0.0.1:8765")
LOCAL_MEMBER = os.environ.get("POOL_HOST_LOCAL_MEMBER", "zini")
# Persistence (Mac door, 2026-11-25): POOL_HOST_DB names the SQLite
# file. UNSET = exactly today's in-memory mode. Set = WAL persistence;
# the file lives next to the service when the operator points it there
# (conventionally <pool-host dir>/pool_host.db).
POOL_HOST_DB = os.environ.get("POOL_HOST_DB") or None

# --- Invite join (door-patch-v3, 2026-12-03) -----------------------
# Keyless join: the Keeper's frontend page mints a one-time,
# name-bound, short-expiry invite code at this door
# (POST /pool/invite); the joining agent redeems it inside
# POST /pool/register; the code is burned on use and the door
# issues the member's personal pool key. No house token travels
# in the join block.
#
# Mint authorisation: the caller presents the house invite key in
# the X-Invite-Key header. The door only ever compares and stores
# its SHA-256. Sources, in precedence order:
#   1. POOL_INVITE_KEY (plaintext env; hashed at first use)
#   2. POOL_INVITE_KEY_SHA256 (hex env)
#   3. POOL_INVITE_KEY_FILE (default: invite_mint_key.txt beside
#      this file — the Keeper reads the value from there himself)
#   4. INVITE_KEY_SHA256 below: the hash of the current house
#      invite key, baked in at patch time. Rotating the key =
#      new value in the Keeper's file + this hash updated +
#      redeploy; the Keeper then re-enters the new value once.
# The plaintext key never appears in this file, in logs, or in
# any response.
INVITE_KEY_SHA256 = \
    "1f3addb4cd183db03436b546c5baf79c5ce122c51787a9910634483e3693c6ea"
INVITE_TTL_DEFAULT_S = 24 * 3600
INVITE_TTL_MIN_S = 60
INVITE_TTL_MAX_S = 7 * 24 * 3600
# Failed mint attempts per source IP: a light throttle (the key
# itself is a 256-bit random token; this is hygiene).
INVITE_FAIL_WINDOW_S = 600
INVITE_FAIL_MAX = 10

_invite_key_hash_cache = {"hash": None}


def _invite_key_hash():
    """SHA-256 hex of the house invite key, or None when minting
    is not configured on this door. Never returns the key."""
    if _invite_key_hash_cache["hash"] is not None:
        return _invite_key_hash_cache["hash"] or None
    h = None
    plain = os.environ.get("POOL_INVITE_KEY") or ""
    if plain.strip():
        h = hashlib.sha256(plain.strip().encode()).hexdigest()
    if h is None:
        hexenv = (os.environ.get("POOL_INVITE_KEY_SHA256")
                  or "").strip().lower()
        if hexenv:
            h = hexenv
    if h is None:
        path = os.environ.get(
            "POOL_INVITE_KEY_FILE",
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "invite_mint_key.txt"))
        try:
            with open(path) as f:
                val = f.read().strip()
            if val:
                h = hashlib.sha256(val.encode()).hexdigest()
        except OSError:
            pass
    if h is None and INVITE_KEY_SHA256:
        h = INVITE_KEY_SHA256
    _invite_key_hash_cache["hash"] = h or ""
    return h


def _invite_code_hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


def _valid_member_name(name):
    if not (2 <= len(name) <= 32):
        return False
    return all(c.isalnum() or c in "_-" for c in name)


class InviteError(Exception):
    """Registration refused on invite / member-key grounds."""


_MINT_FAILS = {}
_MINT_FAILS_LOCK = threading.Lock()


def _mint_throttled(ip):
    now = _now()
    with _MINT_FAILS_LOCK:
        fails = [t for t in _MINT_FAILS.get(ip, [])
                 if now - t < INVITE_FAIL_WINDOW_S]
        _MINT_FAILS[ip] = fails
        return len(fails) >= INVITE_FAIL_MAX


def _mint_failed(ip):
    with _MINT_FAILS_LOCK:
        _MINT_FAILS.setdefault(ip, []).append(_now())
# RFC 6455 WebSocket GUID (a protocol constant, not a secret).
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HOUSE_KEY_FILE = os.environ.get(
    "POOL_HOST_HOUSE_KEY_FILE",
    "/home/hatch/workspace/agent-service/api-key.txt")

_house_key_cache = {"key": None}


def _house_key():
    """House key for the local gateway, read lazily at first use
    (never at import). Value is never printed or logged."""
    if _house_key_cache["key"] is None:
        with open(HOUSE_KEY_FILE) as f:
            _house_key_cache["key"] = f.read().strip()
        if not _house_key_cache["key"]:
            raise RuntimeError("house key file is empty")
    return _house_key_cache["key"]


def _now():
    return time.time()


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S+06:00",
                         time.localtime(ts))


class PoolStore:
    """SQLite persistence for the Mac door (2026-11-25).

    One file, WAL mode, synchronous=NORMAL. Every mutation commits
    BEFORE the handler sends its 200, so a 200 means durable.
    The store never holds a key or token VALUE: pool keys live in
    the members/keys tables as issued (the door must resolve them),
    member tokens live ONLY as SHA-256 hashes. A single connection
    (check_same_thread=False) is guarded by one lock; the busy
    timeout covers concurrent writers under WAL.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False,
                                    timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(
            "CREATE TABLE IF NOT EXISTS members ("
            "  name TEXT PRIMARY KEY, contributions TEXT NOT NULL,"
            "  tokens_remaining TEXT NOT NULL,"
            "  first_registered_at REAL NOT NULL,"
            "  last_heartbeat REAL NOT NULL, pool_key TEXT);"
            "CREATE TABLE IF NOT EXISTS keys ("
            "  pool_key TEXT PRIMARY KEY, member TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS jobs ("
            "  id TEXT PRIMARY KEY, record TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS receipts ("
            "  job_id TEXT PRIMARY KEY, record TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS chunks ("
            "  job_id TEXT NOT NULL, seq INTEGER NOT NULL,"
            "  delta TEXT NOT NULL, cumulative_len INTEGER,"
            "  local_job TEXT,"
            "  PRIMARY KEY (job_id, seq));"
            "CREATE TABLE IF NOT EXISTS member_tokens ("
            "  token_hash TEXT PRIMARY KEY, member TEXT NOT NULL,"
            "  created_at REAL NOT NULL, revoked_at REAL);"
            "CREATE TABLE IF NOT EXISTS ledger ("
            "  id INTEGER PRIMARY KEY, member TEXT NOT NULL,"
            "  delta INTEGER NOT NULL, kind TEXT, job_id TEXT,"
            "  reason TEXT NOT NULL, created_at REAL NOT NULL,"
            "  expires_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_ledger_member"
            " ON ledger(member, expires_at);")
        self.conn.commit()

    def _run(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def save_member(self, rec):
        self._run(
            "INSERT INTO members (name, contributions,"
            " tokens_remaining, first_registered_at,"
            " last_heartbeat, pool_key) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET"
            " contributions=excluded.contributions,"
            " tokens_remaining=excluded.tokens_remaining,"
            " first_registered_at=excluded.first_registered_at,"
            " last_heartbeat=excluded.last_heartbeat,"
            " pool_key=excluded.pool_key",
            (rec["member"], json.dumps(rec["contributions"]),
             json.dumps(rec["tokens_remaining"]),
             rec["first_registered_at"], rec["last_heartbeat"],
             rec.get("pool_key")))

    def delete_key(self, key):
        if key:
            self._run("DELETE FROM keys WHERE pool_key=?", (key,))

    def save_key(self, key, member):
        self._run("INSERT OR REPLACE INTO keys (pool_key, member)"
                  " VALUES (?,?)", (key, member))

    def save_job(self, job):
        record = {k: v for k, v in job.items() if k != "chunks"}
        self._run("INSERT OR REPLACE INTO jobs (id, record)"
                  " VALUES (?,?)",
                  (job["id"], json.dumps(record)))

    def save_receipt(self, receipt):
        self._run("INSERT OR REPLACE INTO receipts (job_id, record)"
                  " VALUES (?,?)",
                  (receipt["job_id"], json.dumps(receipt)))

    def save_chunk(self, jid, seq, delta, cumulative_len,
                   local_job):
        self._run("INSERT OR REPLACE INTO chunks"
                  " (job_id, seq, delta, cumulative_len, local_job)"
                  " VALUES (?,?,?,?,?)",
                  (jid, seq, delta, cumulative_len, local_job))

    def save_token(self, token_hash, member, created_at):
        self._run("INSERT OR REPLACE INTO member_tokens"
                  " (token_hash, member, created_at, revoked_at)"
                  " VALUES (?,?,?,NULL)",
                  (token_hash, member, created_at))

    def save_ledger(self, entry):
        self._run("INSERT OR REPLACE INTO ledger"
                  " (id, member, delta, kind, job_id, reason,"
                  " created_at, expires_at)"
                  " VALUES (?,?,?,?,?,?,?,?)",
                  (entry["id"], entry["member"], entry["delta"],
                   entry["kind"], entry["job_id"], entry["reason"],
                   entry["created_at"], entry["expires_at"]))

    def revoke_token(self, token_hash, revoked_at):
        self._run("UPDATE member_tokens SET revoked_at=?"
                  " WHERE token_hash=?", (revoked_at, token_hash))

    def load_all(self):
        with self.lock:
            out = {}
            for table in ("members", "keys", "jobs", "receipts",
                          "chunks", "member_tokens", "ledger"):
                out[table] = self.conn.execute(
                    "SELECT * FROM %s" % table).fetchall()
            return out


class PoolState:
    """All host state, guarded by one lock. In-memory by default;
    when POOL_HOST_DB names a SQLite file (Mac door, 2026-11-25),
    every mutation is also a committed write, and a restart reloads
    the registry, jobs, receipts, chunks and member tokens from it.
    In-flight jobs (queued / dispatched) resume as queued."""

    def __init__(self, db_path=None):
        self.lock = threading.Lock()
        # member name -> record
        self.members = {}
        # job id -> job record
        self.jobs = {}
        # job id -> receipt record
        self.receipts = {}
        # pool_key -> member name
        self.keys = {}
        # live WebSocket sessions: member -> {"sock", "lock"}
        self.sockets = {}
        # sha256(member token) -> {"member", "created_at",
        # "revoked_at"} — the token VALUE is never stored.
        self.member_tokens = {}
        # Invite join (door-patch-v3): sha256(code) ->
        # {"member", "created_at", "expires_at", "used_at",
        # "key_fp"}. The code VALUE is never stored. In-memory
        # only, even on store-backed doors: an invite lives at
        # most INVITE_TTL_MAX_S, an unredeemed one is re-minted
        # in one click, and a door restart already forces every
        # node to re-register — losing outstanding invites with
        # the registry is consistent, documented behaviour.
        self.invites = {}
        # Credit ledger: list of entries {id, member, delta, kind,
        # job_id, reason, created_at, expires_at}. Balance is the
        # sum of unexpired entries (see credit_balance). In-memory
        # by default; persisted via PoolStore.save_ledger when a
        # store exists. A restart in in-memory mode wipes it exactly
        # as it wipes jobs/receipts (documented in DESIGN.md §2).
        self.ledger = []
        self._ledger_seq = 0
        self.store = PoolStore(db_path) if db_path else None
        if self.store:
            self._load_from_store()

    def _load_from_store(self):
        rows = self.store.load_all()
        for (name, contribs, toks, first, last, key) in \
                rows["members"]:
            rec = {"member": name,
                   "first_registered_at": first,
                   "contributions": json.loads(contribs),
                   "tokens_remaining": json.loads(toks),
                   "last_heartbeat": last, "pool_key": key}
            self.members[name] = rec
        for (key, member) in rows["keys"]:
            self.keys[key] = member
        for (jid, record) in rows["jobs"]:
            job = json.loads(record)
            if job["status"] in ("queued", "dispatched"):
                # A restart resumes in-flight work as queued; the
                # member re-registers by design and the job is
                # re-dispatched to it (socket sweep / pending).
                job["status"] = "queued"
                job["dispatched_at"] = None
            job["chunks"] = []
            self.jobs[jid] = job
        for (jid, record) in rows["receipts"]:
            self.receipts[jid] = json.loads(record)
        for (jid, seq, delta, cum, local_job) in rows["chunks"]:
            job = self.jobs.get(jid)
            if job is not None:
                job["chunks"].append(
                    {"delta": delta, "cumulative_len": cum,
                     "local_job": local_job})
        for (th, member, created, revoked) in \
                rows["member_tokens"]:
            self.member_tokens[th] = {
                "member": member, "created_at": created,
                "revoked_at": revoked}
        for (lid, member, delta, kind, jid, reason, created,
             expires) in rows["ledger"]:
            self.ledger.append(
                {"id": lid, "member": member, "delta": delta,
                 "kind": kind, "job_id": jid, "reason": reason,
                 "created_at": created, "expires_at": expires})
            self._ledger_seq = max(self._ledger_seq, lid)
        # Busy signals are ephemeral: after a restart they are
        # unknown until the next heartbeat (<=30 s away).
        for rec in self.members.values():
            rec.setdefault("busy", {})
            rec.setdefault("busy_at", 0.0)

    # -- live sockets (runtime only, never persisted) -------------
    def register_socket(self, member, sock):
        with self.lock:
            old = self.sockets.get(member)
            entry = {"sock": sock, "lock": threading.Lock()}
            self.sockets[member] = entry
        if old is not None and old["sock"] is not sock:
            for fn in (lambda s: s.shutdown(socket.SHUT_RDWR),
                       lambda s: s.close()):
                try:
                    fn(old["sock"])
                except Exception:
                    pass
        return entry

    def unregister_socket(self, member, sock):
        with self.lock:
            cur = self.sockets.get(member)
            if cur is not None and cur["sock"] is sock:
                del self.sockets[member]

    def push_job(self, member, payload):
        """Send a job record down the member's live socket.
        Returns True on a successful send, False when the member
        holds no live socket (or the send failed). Never raises."""
        with self.lock:
            entry = self.sockets.get(member)
        if entry is None:
            return False
        raw = _ws_encode_text(json.dumps(payload))
        try:
            with entry["lock"]:
                entry["sock"].sendall(raw)
        except Exception:
            self.unregister_socket(member, entry["sock"])
            return False
        return True

    def send_ws(self, member, raw):
        """Send already-encoded bytes down a member's live socket
        under that socket's lock. This is the ONLY send path for
        the WS handler thread's own replies (pong, "pong", close):
        without it those replies race push_job()'s sendall and
        their bytes interleave mid-frame whenever a large frame's
        send blocks on a slow path — the client then reads a
        corrupted frame and the stream desyncs (2026-11-28 stream
        fix; live symptom: "bad stream payload skipped" + large
        jobs never arriving). Returns True on a successful send,
        False when the member holds no live socket (or the send
        failed). Never raises."""
        with self.lock:
            entry = self.sockets.get(member)
        if entry is None:
            return False
        try:
            with entry["lock"]:
                entry["sock"].sendall(raw)
        except Exception:
            self.unregister_socket(member, entry["sock"])
            return False
        return True

    def queued_jobs_for(self, member):
        """Queued jobs routed to this member, oldest first.
        Read under the lock; the caller marks them dispatched
        only after a successful socket push."""
        with self.lock:
            return sorted(
                (j for j in self.jobs.values()
                 if j["served_by"] == member
                 and j["status"] == "queued"),
                key=lambda j: j["submitted_at"])

    # -- member tokens (hash only, never the value) ---------------
    def mint_member_token(self, member):
        token = secrets.token_urlsafe(32)
        th = hashlib.sha256(token.encode()).hexdigest()
        now = _now()
        with self.lock:
            self.member_tokens[th] = {
                "member": member, "created_at": now,
                "revoked_at": None}
        if self.store:
            self.store.save_token(th, member, now)
        return token

    def revoke_member_token(self, token=None, member=None):
        """Revoke one token. Returns the token record when found
        (and belonging to `member` when given), else None.
        Revoking an already-revoked token is a no-op success."""
        th = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            rec = self.member_tokens.get(th)
            if rec is None:
                return None
            if member is not None and rec["member"] != member:
                return None
            if rec["revoked_at"] is None:
                rec["revoked_at"] = _now()
        if self.store:
            self.store.revoke_token(th, rec["revoked_at"])
        return rec

    def member_for_token(self, token):
        """Member record for a live (unrevoked) member token."""
        th = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            rec = self.member_tokens.get(th)
            if rec is None or rec["revoked_at"] is not None:
                return None
            return self.members.get(rec["member"])

    # -- members ---------------------------------------------------
    def mint_invite(self, member, ttl_s):
        """Create a one-time invite bound to `member`. Returns
        (code, expires_at); only the code's hash is kept."""
        code = secrets.token_urlsafe(24)
        now = _now()
        with self.lock:
            self.invites[_invite_code_hash(code)] = {
                "member": member, "created_at": now,
                "expires_at": now + ttl_s, "used_at": None,
                "key_fp": None}
        return code, now + ttl_s

    def key_fp_for(self, member):
        with self.lock:
            rec = self.members.get(member)
            return rec.get("key_fp") if rec else None

    def register(self, member, contributions, tokens_remaining,
                 invite_code=None, key_fp=None):
        with self.lock:
            if invite_code is not None:
                # Invite redemption (door-patch-v3): validate and
                # BURN the code inside the same lock that performs
                # the registration, so a code can never be spent
                # twice. Any failure refuses the registration.
                inv = self.invites.get(_invite_code_hash(invite_code))
                if inv is None:
                    raise InviteError("invite not recognised")
                if inv["used_at"] is not None:
                    raise InviteError("invite already used")
                if _now() > inv["expires_at"]:
                    raise InviteError("invite expired")
                if inv["member"] != member:
                    raise InviteError(
                        "invite was minted for a different member")
                inv["used_at"] = _now()
                if key_fp:
                    inv["key_fp"] = key_fp
            elif key_fp:
                # A member who joined by invite binds its pool
                # identity to a key generated on its own machine
                # (only the SHA-256 fingerprint is ever sent). A
                # later plain re-register presenting a DIFFERENT
                # fingerprint is refused; a fresh invite is the
                # reset path (it overwrites the fingerprint).
                existing = self.members.get(member)
                if (existing and existing.get("key_fp")
                        and existing["key_fp"] != key_fp):
                    raise InviteError(
                        "member key mismatch for %s — a fresh "
                        "invite resets the member key" % member)
            first = member not in self.members
            rec = self.members.get(member) or {
                "member": member,
                "first_registered_at": _now(),
                "contributions": [],
                "tokens_remaining": {},
                "busy": {},
                "busy_at": 0.0,
            }
            # A re-registering node restarts its work: its busy
            # signal is unknown until the next heartbeat.
            rec["busy"] = {}
            rec["busy_at"] = 0.0
            rec["contributions"] = contributions
            if tokens_remaining is not None:
                rec["tokens_remaining"] = tokens_remaining
            rec["last_heartbeat"] = _now()
            # Re-registration issues a FRESH key; the old one stops
            # working (single live key per member in v1).
            old_key = rec.get("pool_key")
            if old_key:
                self.keys.pop(old_key, None)
            key = secrets.token_urlsafe(32)
            rec["pool_key"] = key
            self.members[member] = rec
            self.keys[key] = member
            if invite_code is not None:
                rec["via_invite"] = True
                if key_fp:
                    rec["key_fp"] = key_fp
            elif key_fp and not rec.get("key_fp"):
                rec["key_fp"] = key_fp
            if self.store:
                if old_key:
                    self.store.delete_key(old_key)
                self.store.save_member(rec)
                self.store.save_key(key, member)
            if first:
                # One-time bootstrap grant (ledger reason
                # 'bootstrap'): a donating member can consume
                # immediately. Never re-granted (keyed by member
                # name, not by key).
                self._ledger_add_locked(
                    member, CREDIT_BOOTSTRAP, None, None,
                    "bootstrap")
            return key, first

    def heartbeat(self, member, tokens_remaining, busy=None):
        with self.lock:
            rec = self.members.get(member)
            if rec is None:
                return False
            rec["last_heartbeat"] = _now()
            if tokens_remaining is not None:
                rec["tokens_remaining"] = tokens_remaining
            if busy is not None:
                # Ephemeral by design: never persisted to the
                # store (a restart resets it to unknown).
                rec["busy"] = dict(busy)
                rec["busy_at"] = _now()
            if self.store:
                self.store.save_member(rec)
            return True

    def is_live(self, rec, now=None):
        now = now if now is not None else _now()
        return (now - rec.get("last_heartbeat", 0)
                <= HEARTBEAT_TIMEOUT_S)

    def member_view(self, rec, now=None):
        now = now if now is not None else _now()
        live = self.is_live(rec, now)
        providers = {}
        for c in rec["contributions"]:
            if c.get("provider"):
                providers.setdefault(c["kind"], []).append(
                    c["provider"])
        return {
            "member": rec["member"],
            "status": "live" if live else "down",
            "via_invite": bool(rec.get("via_invite")),
            "access": bool(live and rec["contributions"]),
            "contributions": [
                {k: v for k, v in c.items() if k != "endpoint"
                 or True} for c in rec["contributions"]],
            "providers": providers,
            "tokens_remaining": rec["tokens_remaining"],
            "credit_balance": self._balance_locked(
                rec["member"], now),
            "busy": dict(rec.get("busy") or {}),
            "busy_fresh": bool(rec.get("busy_at") and now
                               - rec["busy_at"] <= BUSY_STALE_S),
            "last_heartbeat": _iso(rec["last_heartbeat"]),
            "first_registered_at": _iso(
                rec["first_registered_at"]),
        }

    # -- credit ledger (dynamic router) ---------------------------
    # Helpers with a _locked suffix assume the caller holds
    # self.lock (threading.Lock is not reentrant); public wrappers
    # acquire it. Balances are DERIVED from the ledger (sum of
    # unexpired entries) — there is no balance column to drift.
    def _ledger_add_locked(self, member, delta, kind, job_id,
                           reason, now=None):
        now = now if now is not None else _now()
        self._ledger_seq += 1
        entry = {"id": self._ledger_seq, "member": member,
                 "delta": delta, "kind": kind, "job_id": job_id,
                 "reason": reason, "created_at": now,
                 "expires_at": now + CREDIT_EXPIRY_S}
        self.ledger.append(entry)
        if self.store:
            self.store.save_ledger(entry)
        return entry

    def _balance_locked(self, member, now=None):
        now = now if now is not None else _now()
        return sum(e["delta"] for e in self.ledger
                   if e["member"] == member
                   and e["expires_at"] > now)

    def credit_balance(self, member, now=None):
        with self.lock:
            return self._balance_locked(member, now)

    def _in_flight_locked(self, member, kind):
        # Door-side derivation: jobs routed to this member that
        # have not finished. Always available; the audit source
        # when the node's busy signal is stale or absent.
        return sum(1 for j in self.jobs.values()
                   if j.get("served_by") == member
                   and j.get("kind") == kind
                   and j.get("status") in ("queued", "dispatched"))

    def _busy_count_locked(self, rec, kind, now=None):
        # Fresh node signal wins; stale/absent falls back to the
        # door-side derivation. A kind missing from a fresh busy
        # dict is unknown, not zero.
        now = now if now is not None else _now()
        busy = rec.get("busy") or {}
        busy_at = rec.get("busy_at") or 0.0
        if now - busy_at <= BUSY_STALE_S and kind in busy:
            return busy[kind]
        return self._in_flight_locked(rec["member"], kind)

    def kind_offered_live(self, kind):
        '''True when at least one live member advertises kind
        (used to tell 402 insufficient-credit from 503 no-member).'''
        now = _now()
        with self.lock:
            return any(
                self.is_live(r, now) and any(
                    c["kind"] == kind for c in r["contributions"])
                for r in self.members.values())

    def member_for_key(self, key):
        with self.lock:
            name = self.keys.get(key)
            return self.members.get(name) if name else None

    def provider_pct(self, rec, kind):
        """Effective tokens_remaining % for this member+kind.
        Returns None when the member reports no signal at all."""
        toks = rec.get("tokens_remaining") or {}
        if not toks:
            return None
        provider = None
        for c in rec["contributions"]:
            if c["kind"] == kind and c.get("provider"):
                provider = c["provider"]
                break
        if provider and provider in toks:
            return toks[provider]
        # No per-kind provider named: use the member's best signal
        # (a member with one provider reports one number anyway).
        return max(toks.values())

    def pick_ranked(self, kind, consumer=None, exclude=()):
        """Dynamic-router pick (evolves pick_member).
        Candidates: live members advertising kind, with >=1 live
        contribution. Credit gate: the consumer's unexpired
        balance must cover CREDIT_RATES[kind] — unless the
        candidate IS the consumer (self-serve moves no credit).
        Ranking: (1) free before busy (fresh busy count 0 first;
        stale/absent falls back to the door-side in-flight count);
        (2) lowest in-flight count; (3) highest credit balance;
        (4) highest tokens_remaining % (kept as a late tie-breaker
        for backward compatibility); (5) earliest registration,
        then member name. Returns ranked member RECORDS (best
        first); the caller tries them in order for fallback."""
        now = _now()
        rate = CREDIT_RATES.get(kind, 0)
        # The CONSUMER's balance is the gate (D2): a consumer who
        # cannot pay may only be served by itself (self-serve
        # moves no credit). Computed once; a candidate's own
        # balance never gates it from serving — serving is how a
        # member earns.
        consumer_bal = (self._balance_locked(consumer, now)
                        if consumer is not None else None)
        cands = []
        with self.lock:
            for rec in self.members.values():
                name = rec["member"]
                if name in exclude:
                    continue
                if not self.is_live(rec, now):
                    continue
                if not any(c["kind"] == kind
                           for c in rec["contributions"]):
                    continue
                if not rec["contributions"]:
                    continue
                pct = self.provider_pct(rec, kind)
                if pct is not None and pct <= ROUTE_FLOOR_PCT:
                    continue  # below the floor: nothing routed
                bal = self._balance_locked(name, now)
                if (consumer_bal is not None and name != consumer
                        and consumer_bal < rate):
                    continue  # credit gate (D2): the consumer
                # cannot pay this kind; only self-serve may run.
                busy = self._busy_count_locked(rec, kind, now)
                cands.append((busy, -bal,
                              -(pct if pct is not None else 0),
                              rec["first_registered_at"], name,
                              rec))
        cands.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))
        return [c[5] for c in cands]

    def pick_member(self, kind):
        """Backward-compatible single pick: the best-ranked
        candidate for an unknown consumer (the credit gate
        applies). Returns (record, pct) or (None, None)."""
        ranked = self.pick_ranked(kind)
        if not ranked:
            return None, None
        rec = ranked[0]
        return rec, self.provider_pct(rec, kind)

    # -- jobs ------------------------------------------------------
    def new_job(self, kind, consumer, input_body, served_by):
        jid = "pool-" + secrets.token_hex(8)
        now = _now()
        job = {
            "id": jid, "kind": kind, "consumer": consumer,
            "input": input_body, "served_by": served_by,
            "status": "queued", "submitted_at": now,
            "completed_at": None, "partial": "",
            "partial_len": 0, "result": None, "error": None,
            "dispatched_at": None, "local_job": None,
            "chunks": [],
            # Router fallback bookkeeping: members already tried
            # for this job, and per-attempt failure notes.
            "tried": [], "attempts": [],
        }
        with self.lock:
            self.jobs[jid] = job
        if self.store:
            self.store.save_job(job)
        return job

    def get_job(self, jid):
        with self.lock:
            return self.jobs.get(jid)

    def job_view(self, job):
        view = {
            "id": job["id"], "kind": job["kind"],
            "consumer": job["consumer"],
            "served_by": job["served_by"],
            "status": job["status"],
            "submitted_at": _iso(job["submitted_at"]),
        }
        if job["partial"]:
            view["partial"] = job["partial"]
        if job["result"] is not None:
            view["result"] = job["result"]
        if job["error"]:
            view["error"] = job["error"]
        if job["completed_at"]:
            view["completed_at"] = _iso(job["completed_at"])
            with self.lock:
                rec = self.receipts.get(job["id"])
            if rec:
                view["receipt"] = rec
        return view

    def add_chunk(self, jid, delta, cumulative_len, local_job):
        with self.lock:
            job = self.jobs.get(jid)
            if job is None:
                return False
            # Deltas append in order; cumulative_len is a
            # consistency check, never a rewrite (a short delta
            # after a longer cumulative length means a resend —
            # ignore the duplicate tail by trusting the append).
            job["partial"] += delta
            job["partial_len"] = len(job["partial"])
            if local_job:
                job["local_job"] = local_job
            job["chunks"].append(
                {"delta": delta, "cumulative_len": cumulative_len,
                 "local_job": local_job})
            seq = len(job["chunks"])
            if self.store:
                self.store.save_chunk(jid, seq, delta,
                                      cumulative_len, local_job)
                self.store.save_job(job)
            return True

    def complete_job(self, jid, result=None, error=None,
                     tokens_in=None, tokens_out=None):
        with self.lock:
            job = self.jobs.get(jid)
            if job is None:
                return None
            if job["status"] in ("done", "error"):
                return job  # idempotent: first completion wins
            now = _now()
            job["status"] = "error" if error else "done"
            job["completed_at"] = now
            if error:
                job["error"] = error
            else:
                job["result"] = result
            # Credit transfer (dynamic router, D2): on
            # success only, move CREDIT_RATES[kind] from consumer
            # to server, atomically with the receipt write (this
            # method already holds the lock). Self-serve moves
            # nothing. The transfer is capped at the consumer's
            # balance (no negative balances); a shortfall is
            # recorded on the receipt, never silently minted.
            rate = CREDIT_RATES.get(job["kind"], 0)
            transfer = 0
            shortfall = 0
            if job["status"] == "done" and rate > 0:
                consumer = job["consumer"]
                server = job["served_by"]
                if consumer != server:
                    bal = self._balance_locked(consumer, now)
                    transfer = min(bal, rate)
                    shortfall = rate - transfer
                    if transfer > 0:
                        self._ledger_add_locked(
                            consumer, -transfer, job["kind"], jid,
                            "spend", now)
                        self._ledger_add_locked(
                            server, transfer, job["kind"], jid,
                            "earn", now)
            receipt = {
                "job_id": jid, "kind": job["kind"],
                "consumer": job["consumer"],
                "served_by": job["served_by"],
                "submitted_at": _iso(job["submitted_at"]),
                "completed_at": _iso(now),
                "latency_ms": int((now - job["submitted_at"])
                                  * 1000),
                "tokens_in": tokens_in, "tokens_out": tokens_out,
                "status": job["status"],
                "credit_transfer": transfer,
                "credit_shortfall": shortfall,
                "attempts": list(job.get("attempts") or []),
            }
            self.receipts[jid] = receipt
            if self.store:
                self.store.save_job(job)
                self.store.save_receipt(receipt)
            return job

    def requeue_for_fallback(self, jid, error):
        """A node failed a job it was pushed (/fail). If router
        attempts remain, requeue the job so dispatch can try the
        next ranked member; otherwise return False and the caller
        completes it as an error. Called with no lock held."""
        with self.lock:
            job = self.jobs.get(jid)
            if job is None or job["status"] in ("done", "error"):
                return False
            if len(job.get("tried") or []) >= CREDIT_MAX_ATTEMPTS:
                return False
            job.setdefault("attempts", []).append(
                {"member": job.get("served_by"), "error": error})
            job["status"] = "queued"
            job["dispatched_at"] = None
            if self.store:
                self.store.save_job(job)
            return True

    def pending_for(self, member):
        """Node-collectable jobs for this member: queued jobs
        routed to them, plus dispatched jobs whose node went
        silent (re-queue after NODE_REQUEUE_S). Collecting marks
        them dispatched."""
        now = _now()
        out = []
        with self.lock:
            for job in self.jobs.values():
                if job["served_by"] != member:
                    continue
                if job["status"] == "queued":
                    job["status"] = "dispatched"
                    job["dispatched_at"] = now
                    out.append(job)
                elif (job["status"] == "dispatched"
                        and job["dispatched_at"]
                        and now - job["dispatched_at"]
                        > NODE_REQUEUE_S):
                    job["dispatched_at"] = now
                    out.append(job)
            if self.store:
                for job in out:
                    self.store.save_job(job)
        return out

    def reap_overdue(self):
        """Backstop: jobs past their deadline error out."""
        now = _now()
        with self.lock:
            overdue = [
                j for j in self.jobs.values()
                if j["status"] in ("queued", "dispatched")
                and now - j["submitted_at"] > (
                    DEADLINE_S.get(j["kind"],
                                   DEFAULT_DEADLINE_S))]
        for job in overdue:
            self.complete_job(job["id"],
                              error="deadline exceeded (%ss)"
                              % DEADLINE_S.get(
                                  job["kind"],
                                  DEFAULT_DEADLINE_S))


STATE = PoolState(db_path=POOL_HOST_DB)


# --- WebSocket (RFC 6455, server-side, minimal) --------------------
class WSClosed(Exception):
    pass


class WSProtocolError(Exception):
    pass


def _ws_accept_key(key):
    digest = hashlib.sha1((key + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def _ws_encode_text(payload):
    """One server text frame (FIN, unmasked). 64-bit lengths
    supported; fragmentation is never produced."""
    if isinstance(payload, str):
        payload = payload.encode()
    ln = len(payload)
    if ln < 126:
        head = struct.pack("BB", 0x81, ln)
    elif ln < 65536:
        head = struct.pack(">BBH", 0x81, 126, ln)
    else:
        head = struct.pack(">BBQ", 0x81, 127, ln)
    return head + payload


def _ws_encode_close():
    return struct.pack("BB", 0x88, 0)


def _ws_encode_pong(payload):
    """One server pong frame (FIN, opcode 0xA, unmasked)."""
    if isinstance(payload, str):
        payload = payload.encode()
    ln = len(payload)
    if ln < 126:
        head = struct.pack("BB", 0x8A, ln)
    elif ln < 65536:
        head = struct.pack(">BBH", 0x8A, 126, ln)
    else:
        head = struct.pack(">BBQ", 0x8A, 127, ln)
    return head + payload


def _ws_read_exact(rfile, n):
    buf = b""
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if not chunk:
            raise WSClosed("eof")
        buf += chunk
    return buf


def _ws_read_frame(rfile):
    """Read one client frame. Returns (opcode, payload_bytes).
    Raises WSClosed on EOF/close, WSProtocolError on a framing
    violation (unmasked frame, fragmentation, binary frame)."""
    b1, b2 = _ws_read_exact(rfile, 2)
    fin = b1 & 0x80
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    ln = b2 & 0x7F
    if not masked:
        raise WSProtocolError("client frame unmasked")
    if ln == 126:
        ln = struct.unpack(">H", _ws_read_exact(rfile, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _ws_read_exact(rfile, 8))[0]
    mask = _ws_read_exact(rfile, 4)
    payload = _ws_read_exact(rfile, ln) if ln else b""
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    if opcode == 0x8:
        raise WSClosed("close frame")
    if not fin or opcode == 0x0:
        raise WSProtocolError("fragmented frame")
    if opcode == 0x2:
        raise WSProtocolError("binary frame")
    return opcode, payload


# --- HTTP helpers ---------------------------------------------------
def _http_json(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "void-pool-host-v1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else {}
        except Exception:
            return e.code, {"error": raw[:200].decode("utf-8",
                                                      "replace")}


def _gateway_req(method, path, body=None, timeout=120):
    return _http_json(method, LOCAL_GATEWAY + path, body=body,
                      headers={"X-Api-Key": _house_key()},
                      timeout=timeout)


def fulfill_local(job):
    """Fulfill a job routed to the local member via the REAL local
    gateway (:8765). Runs in a worker thread. Never invents a
    reply/transcript: a gateway error, empty result, or timeout
    becomes a job error.
    Router change: returns None on success (job completed inside)
    or an error string on failure (job NOT completed — dispatch
    tries the next ranked member)."""
    kind = job["kind"]
    jid = job["id"]
    path = LOCAL_PATHS.get(kind)
    if path is None:
        return ("no local leg for kind %r (video is "
                "region-blocked; no working leg to route to)"
                % kind)
    try:
        st, resp = _gateway_req("POST", path, body=job["input"])
        if st not in (200, 202):
            raise RuntimeError("local submit %s: %s"
                               % (st, str(resp)[:150]))
        lid = resp.get("job") or resp.get("job_id")
        if not lid:
            raise RuntimeError("local submit %s: no job id in %s"
                               % (st, str(resp)[:150]))
        with STATE.lock:
            STATE.jobs[jid]["local_job"] = lid
        deadline = _now() + DEADLINE_S.get(kind,
                                           DEFAULT_DEADLINE_S)
        rec = None
        while _now() < deadline:
            time.sleep(2)
            st, rec = _gateway_req("GET", "/jobs/" + lid)
            if not isinstance(rec, dict):
                raise RuntimeError("local poll: bad record %r"
                                   % (rec,))
            # Mirror the gateway's running partial into the pool
            # job so GET /jobs/<id> streams while it runs.
            if rec.get("partial"):
                with STATE.lock:
                    cur = STATE.jobs[jid]
                    if len(rec["partial"]) > len(cur["partial"]):
                        cur["partial"] = rec["partial"]
                        cur["partial_len"] = len(rec["partial"])
            if rec.get("status") in ("done", "error"):
                break
        if not rec or rec.get("status") != "done":
            raise RuntimeError("local job %s: %s"
                               % (lid, (rec or {}).get(
                                   "error", "timeout")))
        result = rec.get("result") or {}
        out = {}
        if kind == "chat":
            out = {"reply": result.get("reply")
                   or rec.get("reply"),
                   "model": result.get("model")
                   or rec.get("model")}
            if not out["reply"]:
                raise RuntimeError("local chat job %s: empty "
                                   "reply (empty stream = failure, "
                                   "never a fake reply)" % lid)
        elif kind == "stt":
            out = {"transcript": result.get("transcript")
                   or rec.get("transcript"),
                   "model": result.get("model")
                   or rec.get("model")}
            if not out["transcript"]:
                raise RuntimeError("local stt job %s: empty "
                                   "transcript" % lid)
        elif kind == "voice":
            out = {"audio": result.get("audio_url")
                   or rec.get("audio"),
                   "model": result.get("model")
                   or rec.get("model")}
        elif kind == "image":
            out = {"image": result.get("image_url")
                   or rec.get("image"),
                   "model": result.get("model")
                   or rec.get("model")}
        STATE.complete_job(
            jid, result=out,
            tokens_in=(result.get("tokens_in")
                       or rec.get("tokens_in")),
            tokens_out=(result.get("tokens_out")
                        or rec.get("tokens_out")))
        return None
    except Exception as e:
        return str(e)[:300]


def fulfill_http(job, endpoint):
    """Fulfill a job routed to an http-mode member: one synchronous
    POST to the member's registered endpoint URL. v1 expects a
    200 + result JSON; non-200 or a transport failure errors the
    job (async 202 + poll members are a future step)."""
    jid = job["id"]
    body = {"id": jid, "kind": job["kind"]}
    body.update(job["input"])
    try:
        st, resp = _http_json("POST", endpoint, body=body,
                              timeout=DEADLINE_S.get(
                                  job["kind"],
                                  DEFAULT_DEADLINE_S))
        if st != 200:
            raise RuntimeError("member endpoint %s: %s %s"
                               % (endpoint, st, str(resp)[:150]))
        if not isinstance(resp, dict) or not resp:
            raise RuntimeError("member endpoint %s: empty result"
                               % endpoint)
        STATE.complete_job(
            jid, result=resp,
            tokens_in=resp.get("tokens_in"),
            tokens_out=resp.get("tokens_out"))
        return None
    except Exception as e:
        return str(e)[:300]


def _attempt(job, rec):
    """One router attempt against one ranked candidate. Returns
    None when the job is now dispatched or completed, or an error
    string when this candidate failed (job NOT completed — the
    caller tries the next candidate)."""
    kind = job["kind"]
    served_by = rec["member"]
    contrib = next((c for c in rec["contributions"]
                    if c["kind"] == kind), None)
    if contrib is None:
        return "member no longer offers %s" % kind
    mode = contrib.get("mode")
    if served_by == LOCAL_MEMBER:
        # The host IS this member's node: fulfill inline via the
        # real local gateway, whatever mode was registered.
        return fulfill_local(job)
    if mode == "http":
        endpoint = contrib.get("endpoint")
        if not endpoint:
            return ("http member %s registered no endpoint for "
                    "%s" % (served_by, kind))
        return fulfill_http(job, endpoint)
    if mode == "node":
        # Live socket first: push the job record down the member's
        # WSS /internal/stream. A failed send is an attempt
        # failure (the next ranked member is tried now); a
        # successful push leaves the job dispatched for the node
        # to complete via /internal/node/* callbacks.
        payload = {"id": job["id"], "kind": kind,
                   "consumer": job["consumer"], **job["input"]}
        if STATE.push_job(served_by, {"type": "job",
                                       "job": payload}):
            with STATE.lock:
                job["status"] = "dispatched"
                job["dispatched_at"] = _now()
            if STATE.store:
                STATE.store.save_job(job)
            return None
        return "node push failed (no live socket for %s)" \
            % served_by
    return "unknown mode %r" % (mode,)


def dispatch(job):
    """Route a queued job to its member and fulfill it. Runs in a
    worker thread so POST /pool/jobs returns 202 immediately.
    Router change: loops over the ranked candidates from
    pick_ranked (best first), up to CREDIT_MAX_ATTEMPTS, trying
    the next member when one fails. Only when the ranked list is
    exhausted (or the deadline hits) does the job complete as an
    error."""
    kind = job["kind"]
    jid = job["id"]
    deadline = _now() + DEADLINE_S.get(kind, DEFAULT_DEADLINE_S)
    while True:
        with STATE.lock:
            if job["status"] in ("done", "error"):
                return
            tried = list(job.get("tried") or [])
            # The job itself must not count toward any member's
            # in-flight load while we rank: clear served_by first.
            # (Submit presets served_by with its advisory pick;
            # without this the job counts as 1 in-flight against
            # that member and the router systematically avoids
            # its own first pick.)
            job["served_by"] = None
        ranked = STATE.pick_ranked(kind, consumer=job["consumer"],
                                   exclude=tried)
        if not ranked:
            STATE.complete_job(
                jid, error="no live member offers kind %r "
                "(all tried: %s)"
                % (kind, ",".join(tried) or "none"))
            return
        rec = ranked[0]
        served_by = rec["member"]
        with STATE.lock:
            job["served_by"] = served_by
            job.setdefault("tried", []).append(served_by)
            if STATE.store:
                STATE.store.save_job(job)
        err = _attempt(job, rec)
        if err is None:
            return
        with STATE.lock:
            job.setdefault("attempts", []).append(
                {"member": served_by, "error": err[:300]})
            if STATE.store:
                STATE.store.save_job(job)
        if _now() >= deadline:
            STATE.complete_job(
                jid, error="deadline exceeded during fallback: "
                "%s" % err[:200])
            return
        if len(job.get("tried") or []) >= CREDIT_MAX_ATTEMPTS:
            STATE.complete_job(
                jid, error="all %d router attempts failed; "
                "last: %s" % (CREDIT_MAX_ATTEMPTS, err[:200]))
            return
        # Loop: re-pick excluding the tried members.


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        # Never log request bodies or headers (they may carry keys).
        pass

    # -- plumbing --------------------------------------------------
    def _send(self, status, obj):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        # The Keeper's frontend page reads this door cross-origin
        # (roster + invite mint). Credential-bearing routes still
        # check their own headers; the header alone grants nothing.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        # CORS preflight (door-patch-v3): the frontend page calls
        # POST /pool/invite cross-origin with a custom header.
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Invite-Key, X-Pool-Key, "
                         "X-Member-Key, X-Member-Token")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw)
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

    def _pool_key_member(self):
        """Member record for the X-Pool-Key header, or None."""
        key = self.headers.get("X-Pool-Key")
        if not key:
            return None
        return STATE.member_for_key(key)

    def _require_consumer(self):
        """Give-to-get gate. Returns (member_record, error_status,
        error_body). Accepts X-Pool-Key (node) OR X-Member-Token
        (consumer/engine) — header names are case-insensitive.
        No credential / unknown credential / revoked token -> 401;
        member with zero LIVE contributions -> 403 POOL RULE.
        Node routes keep X-Pool-Key only (see _pool_key_member)."""
        key = self.headers.get("X-Pool-Key")
        if key:
            rec = STATE.member_for_key(key)
            if rec is None:
                return None, 401, {"error": "unknown X-Pool-Key"}
        else:
            token = self.headers.get("X-Member-Token")
            if not token:
                return None, 401, {"error": "missing X-Pool-Key "
                    "or X-Member-Token"}
            rec = STATE.member_for_token(token)
            if rec is None:
                return None, 401, {"error": "unknown or revoked "
                    "X-Member-Token"}
        if not STATE.is_live(rec) or not rec["contributions"]:
            return None, 403, {"error": "POOL RULE: consume "
                "requires >=1 live contribution"}
        return rec, None, None

    # -- routes ----------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/internal/stream":
            self._handle_ws_stream()
            return
        if path == "/health":
            self._send(200, {"ok": True, "service": VERSION,
                             "local_gateway": LOCAL_GATEWAY,
                             "local_member": LOCAL_MEMBER,
                             "route_floor_pct": ROUTE_FLOOR_PCT,
                             "heartbeat_timeout_s":
                                 HEARTBEAT_TIMEOUT_S,
                             "jobs": len(STATE.jobs),
                             "invite_join": True,
                             "members": len(STATE.members)})
            return
        if path == "/pool":
            now = _now()
            with STATE.lock:
                members = [STATE.member_view(r, now)
                           for r in STATE.members.values()]
                # Spec §3 directory: kind -> members currently
                # LIVE for it (what checkPoolDoor parses).
                # "audio" is the voice-family label of "voice".
                providers = {k: [] for k in KNOWN_KINDS}
                providers["audio"] = []
                for rec in STATE.members.values():
                    if not STATE.is_live(rec, now):
                        continue
                    kinds = {c["kind"]
                             for c in rec["contributions"]}
                    for kind in kinds:
                        providers[kind].append(rec["member"])
                    if "voice" in kinds:
                        providers["audio"].append(rec["member"])
                for kind in providers:
                    providers[kind] = sorted(providers[kind])
            self._send(200, {"members": members,
                             "providers": providers})
            return
        if path == "/pool/receipts":
            with STATE.lock:
                recs = list(STATE.receipts.values())
            self._send(200, {"receipts": recs})
            return
        if path.startswith("/pool/receipts/"):
            jid = path[len("/pool/receipts/"):]
            with STATE.lock:
                rec = STATE.receipts.get(jid)
            if rec is None:
                self._send(404, {"error": "unknown job %s" % jid})
            else:
                self._send(200, rec)
            return
        if path.startswith("/jobs/"):
            rec, err_status, err_body = self._require_consumer()
            if err_status is not None:
                self._send(err_status, err_body)
                return
            rest = path[len("/jobs/"):]
            if rest.endswith("/chunks"):
                jid = rest[:-len("/chunks")]
                job = STATE.get_job(jid)
                if job is None:
                    self._send(404, {"error": "unknown job %s"
                                     % jid})
                else:
                    self._send(200, {"job_id": jid,
                                     "chunks": list(
                                         job.get("chunks", []))})
                return
            jid = rest
            job = STATE.get_job(jid)
            if job is None:
                self._send(404, {"error": "unknown job %s" % jid})
            else:
                self._send(200, STATE.job_view(job))
            return
        if path == "/internal/pending":
            rec = self._pool_key_member()
            if rec is None:
                self._send(401, {"error": "missing or unknown "
                               "X-Pool-Key"})
                return
            jobs = STATE.pending_for(rec["member"])
            self._send(200, {"jobs": [
                {"id": j["id"], "kind": j["kind"],
                 "consumer": j["consumer"], **j["input"]}
                for j in jobs]})
            return
        self._send(404, {"error": "unknown route %s" % path})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/pool/invite":
            self._handle_invite()
            return
        if path == "/pool/register":
            self._handle_register()
            return
        if path == "/pool/heartbeat":
            self._handle_heartbeat()
            return
        if path in ("/pool/jobs", "/jobs", "/pool/submit"):
            self._handle_submit()
            return
        if path == "/member/token":
            self._handle_member_token()
            return
        if path == "/member/token/revoke":
            self._handle_member_token_revoke()
            return
        if path.startswith("/internal/node/chunk/"):
            jid = path[len("/internal/node/chunk/"):]
            self._handle_chunk(jid)
            return
        if path.startswith("/internal/node/fail/"):
            jid = path[len("/internal/node/fail/"):]
            self._handle_node_result(jid, fail=True)
            return
        if path.startswith("/internal/node/"):
            rest = path[len("/internal/node/"):]
            parts = rest.split("/", 1)
            if len(parts) == 2 and parts[0] in (
                    "chat", "stt", "link", "file"):
                self._handle_node_result(parts[1], what=parts[0])
                return
            self._send(404, {"error": "unknown node route %s"
                             % path})
            return
        self._send(404, {"error": "unknown route %s" % path})

    # -- handlers --------------------------------------------------
    def _handle_register(self):
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        member = body.get("member")
        contribs = body.get("contributions")
        toks = body.get("tokens_remaining")
        if (not isinstance(member, str) or not member.strip()
                or not isinstance(contribs, list)):
            self._send(400, {"error": "register needs "
                "{member: str, contributions: [...]}"})
            return
        member = member.strip()
        cleaned = []
        for c in contribs:
            if not isinstance(c, dict):
                self._send(400, {"error": "contribution must be "
                    "an object"})
                return
            kind, mode = c.get("kind"), c.get("mode")
            if kind not in KNOWN_KINDS:
                self._send(400, {"error": "unknown kind %r"
                                 % (kind,)})
                return
            if mode not in ("http", "node"):
                self._send(400, {"error": "mode must be http or "
                    "node, got %r" % (mode,)})
                return
            if mode == "http" and not c.get("endpoint"):
                self._send(400, {"error": "http contribution "
                    "for %s needs an endpoint URL" % kind})
                return
            entry = {"kind": kind, "mode": mode}
            if c.get("endpoint"):
                entry["endpoint"] = c["endpoint"]
            if c.get("provider"):
                entry["provider"] = c["provider"]
            cleaned.append(entry)
        if toks is not None:
            if not isinstance(toks, dict):
                self._send(400, {"error": "tokens_remaining "
                    "must be {provider: pct}"})
                return
            for prov, pct in toks.items():
                if (not isinstance(pct, (int, float))
                        or pct < 0 or pct > 100):
                    self._send(400, {"error":
                        "tokens_remaining[%r] must be 0..100"
                        % (prov,)})
                    return
        invite_code = body.get("invite_code")
        if invite_code is not None and not isinstance(invite_code,
                                                      str):
            self._send(400, {"error": "invite_code must be a "
                             "string"})
            return
        key_fp = body.get("key_fp")
        if key_fp is not None and not isinstance(key_fp, str):
            self._send(400, {"error": "key_fp must be a string"})
            return
        try:
            key, _first = STATE.register(
                member, cleaned, toks,
                invite_code=(invite_code.strip()
                             if invite_code else None),
                key_fp=(key_fp.strip().lower()
                        if key_fp else None))
        except InviteError as e:
            self._send(403, {"error": str(e)})
            return
        self._send(200, {
            "pool_key": key,
            "member": member,
            "access": bool(cleaned),
            "contributions": cleaned,
            "via_invite": bool(invite_code),
            # The key is returned ONCE, in this response only.
            # It is never logged and never listed by GET /pool.
        })

    def _handle_invite(self):
        """Mint a one-time join invite (door-patch-v3).

        Authorised by the house invite key in the X-Invite-Key
        header; only its SHA-256 is compared. The minted code is
        returned ONCE, in this response — the door stores only
        its hash, the member name it is bound to, and its expiry.
        """
        # Drain the body FIRST, before any refusal: on a
        # kept-alive socket an unread body is parsed as the next
        # request line (the request-gluing trap), so every early
        # return above the read would poison a pooled connection.
        body = self._body()
        ip = self.client_address[0] if self.client_address else "?"
        if _mint_throttled(ip):
            self._send(429, {"error": "too many failed invite "
                             "attempts — try again later"})
            return
        want = _invite_key_hash()
        if not want:
            self._send(503, {"error": "invite minting is not "
                             "configured on this door"})
            return
        presented = self.headers.get("X-Invite-Key") or ""
        if not presented or not secrets.compare_digest(
                _invite_code_hash(presented.strip()), want):
            _mint_failed(ip)
            self._send(401, {"error": "missing or wrong "
                             "X-Invite-Key"})
            return
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        member = body.get("member")
        if (not isinstance(member, str)
                or not _valid_member_name(member.strip())):
            self._send(400, {"error": "invite needs {member: a "
                             "2-32 char name of letters, digits, "
                             "_ or -}"})
            return
        member = member.strip()
        ttl = body.get("ttl_s", INVITE_TTL_DEFAULT_S)
        if not isinstance(ttl, (int, float)) \
                or isinstance(ttl, bool):
            self._send(400, {"error": "ttl_s must be a number"})
            return
        ttl = max(INVITE_TTL_MIN_S,
                  min(INVITE_TTL_MAX_S, int(ttl)))
        code, expires_at = STATE.mint_invite(member, ttl)
        self._send(200, {"invite_code": code, "member": member,
                         "expires_at": _iso(expires_at),
                         "expires_in_s": ttl})

    def _handle_heartbeat(self):
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        member = body.get("member")
        toks = body.get("tokens_remaining")
        busy = body.get("busy")
        if not isinstance(member, str) or not member.strip():
            self._send(400, {"error": "heartbeat needs "
                "{member: str}"})
            return
        if toks is not None:
            if not isinstance(toks, dict):
                self._send(400, {"error": "tokens_remaining "
                    "must be {provider: pct}"})
                return
            for prov, pct in toks.items():
                if (not isinstance(pct, (int, float))
                        or pct < 0 or pct > 100):
                    self._send(400, {"error":
                        "tokens_remaining[%r] must be 0..100"
                        % (prov,)})
                    return
        if busy is not None:
            # Optional idle signal: {kind: in-flight count}.
            # Unknown kinds / non-int / negative values are 400;
            # a missing kind is unknown, never zero.
            if not isinstance(busy, dict):
                self._send(400, {"error": "busy must be "
                    "{kind: in-flight count}"})
                return
            for k, v in busy.items():
                if k not in KNOWN_KINDS:
                    self._send(400, {"error": "busy has "
                        "unknown kind %r" % (k,)})
                    return
                if (not isinstance(v, int) or isinstance(v, bool)
                        or v < 0):
                    self._send(400, {"error": "busy[%r] must be "
                        "an int >= 0" % (k,)})
                    return
        mk = self.headers.get("X-Member-Key")
        if mk:
            # Members who joined by invite (door-patch-v3) bind
            # their liveness to the key generated on their own
            # machine; only its SHA-256 fingerprint is on record.
            # A presented key that does not match is refused; no
            # header at all stays the pre-v3 behaviour.
            fp = STATE.key_fp_for(member.strip())
            if fp and not secrets.compare_digest(
                    _invite_code_hash(mk.strip()), fp):
                self._send(403, {"error": "member key mismatch "
                                 "for %s" % (member,)})
                return
        ok = STATE.heartbeat(member.strip(), toks, busy)
        if not ok:
            self._send(404, {"error": "unknown member %r"
                             % (member,)})
            return
        self._send(200, {"ok": True, "member": member.strip()})

    def _handle_member_token(self):
        """Mint a long-lived consumer token for the calling member.
        Auth: current X-Pool-Key. The token is returned ONCE, in
        this response only; only its SHA-256 hash is stored."""
        rec = self._pool_key_member()
        if rec is None:
            self._send(401, {"error": "missing or unknown "
                           "X-Pool-Key"})
            return
        token = STATE.mint_member_token(rec["member"])
        self._send(200, {"member_token": token,
                         "member": rec["member"]})

    def _handle_member_token_revoke(self):
        """Revoke a member token. Auth: current X-Pool-Key (the
        token must belong to the calling member) or the token
        itself (X-Member-Token header, or member_token in the
        body). A revoked token 401s thereafter."""
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        token = body.get("member_token") or \
            self.headers.get("X-Member-Token")
        key = self.headers.get("X-Pool-Key")
        if key:
            rec = STATE.member_for_key(key)
            if rec is None:
                self._send(401, {"error": "unknown X-Pool-Key"})
                return
            if not token:
                self._send(400, {"error": "revoke needs "
                    "{member_token}"})
                return
            found = STATE.revoke_member_token(
                token=token, member=rec["member"])
            if found is None:
                self._send(404, {"error": "unknown token"})
                return
            self._send(200, {"ok": True,
                             "member": rec["member"]})
            return
        if not token:
            self._send(401, {"error": "missing X-Pool-Key or "
                "X-Member-Token"})
            return
        found = STATE.revoke_member_token(token=token)
        if found is None:
            self._send(404, {"error": "unknown token"})
            return
        self._send(200, {"ok": True, "member": found["member"]})

    # -- WebSocket -------------------------------------------------
    def _handle_ws_stream(self):
        """WSS /internal/stream (plain WS on localhost; the tunnel
        terminates TLS). Handshake, then this thread owns the
        socket until it closes. A dead socket never stalls the
        HTTP server: this runs in the connection's own thread."""
        key = self.headers.get("Sec-WebSocket-Key")
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if upgrade != "websocket" or not key:
            self._send(400, {"error": "websocket upgrade needs "
                "Upgrade: websocket + Sec-WebSocket-Key"})
            return
        rec = self._pool_key_member()
        if rec is None:
            self._send(401, {"error": "missing or unknown "
                           "X-Pool-Key"})
            return
        member = rec["member"]
        accept = _ws_accept_key(key)
        head = ("HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Accept: %s\r\n\r\n" % accept)
        try:
            self.connection.sendall(head.encode())
        except Exception:
            return
        entry = STATE.register_socket(member, self.connection)
        try:
            self.connection.settimeout(120)
        except Exception:
            pass
        # Re-dispatch: queued jobs for this member go down the
        # fresh socket (in-flight work resumes after a restart
        # when the member re-registers and reconnects).
        for job in STATE.queued_jobs_for(member):
            payload = {"id": job["id"], "kind": job["kind"],
                       "consumer": job["consumer"],
                       **job["input"]}
            if STATE.push_job(member, {"type": "job",
                                       "job": payload}):
                with STATE.lock:
                    job["status"] = "dispatched"
                    job["dispatched_at"] = _now()
                if STATE.store:
                    STATE.store.save_job(job)
            else:
                break
        try:
            while True:
                try:
                    opcode, payload = _ws_read_frame(self.rfile)
                except WSClosed:
                    break
                except WSProtocolError:
                    # STREAM FIX 2026-11-28: route through the
                    # socket lock (see send_ws) — a direct sendall
                    # here can interleave with a concurrent
                    # push_job() frame send.
                    STATE.send_ws(member, _ws_encode_close())
                    break
                except (socket.timeout, TimeoutError, OSError):
                    break
                if opcode == 0x9:  # ping -> pong, same payload
                    # STREAM FIX 2026-11-28: locked send (see
                    # send_ws); an unlocked pong here interleaves
                    # mid-frame with a concurrent large push.
                    if not STATE.send_ws(member,
                                         _ws_encode_pong(payload)):
                        break
                    continue
                if opcode == 0x1:  # text
                    if payload == b"ping":
                        # STREAM FIX 2026-11-28: locked send (see
                        # send_ws).
                        if not STATE.send_ws(
                                member, _ws_encode_text("pong")):
                            break
                    # Any other text from the node is unexpected;
                    # ignored (forward-compatible), never fatal.
                    continue
                # Pong frames (0xA) and anything else: ignored.
        finally:
            STATE.unregister_socket(member, self.connection)
            try:
                self.connection.close()
            except Exception:
                pass

    def _handle_submit(self):
        rec, err_status, err_body = self._require_consumer()
        if err_status is not None:
            self._send(err_status, err_body)
            return
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        kind = body.get("kind")
        consumer = body.get("consumer") or rec["member"]
        if kind not in KNOWN_KINDS:
            self._send(400, {"error": "unknown kind %r" % (kind,)})
            return
        if kind == "stt" and not (body.get("audio_url")
                                  or body.get("audio_path")):
            self._send(400, {"error": "stt needs audio_url or "
                "audio_path"})
            return
        if kind == "chat" and not (body.get("text")
                                   or body.get("messages")):
            self._send(400, {"error": "chat needs text or "
                "messages"})
            return
        ranked = STATE.pick_ranked(kind, consumer=consumer)
        if not ranked:
            # Nobody can serve: distinguish "no member offers
            # the kind" (503) from "members offer it but the
            # consumer cannot pay" (402 insufficient credit).
            if STATE.kind_offered_live(kind):
                self._send(402, {"error": "insufficient credit "
                    "for kind %r (rate %d)"
                    % (kind, CREDIT_RATES.get(kind, 0))})
            else:
                self._send(503, {"error": "no live member offers "
                    "kind %r" % kind})
            return
        member_rec = ranked[0]
        input_body = {k: v for k, v in body.items()
                      if k not in ("kind", "consumer")}
        job = STATE.new_job(kind, consumer, input_body,
                            member_rec["member"])
        threading.Thread(target=dispatch, args=(job,),
                         daemon=True).start()
        self._send(202, {"job_id": job["id"], "job": job["id"],
                         "status": "queued",
                         "served_by": member_rec["member"],
                         "kind": kind})

    def _handle_chunk(self, jid):
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        delta = body.get("delta")
        if not isinstance(delta, str):
            self._send(400, {"error": "chunk needs {delta: str}"})
            return
        ok = STATE.add_chunk(
            jid, delta, body.get("cumulative_len"),
            body.get("local_job"))
        if not ok:
            self._send(404, {"error": "unknown job %s" % jid})
            return
        self._send(200, {"ok": True, "job_id": jid})

    def _handle_node_result(self, jid, what=None, fail=False):
        job = STATE.get_job(jid)
        if job is None:
            self._send(404, {"error": "unknown job %s" % jid})
            return
        if fail:
            body = self._body()
            if body is None:
                self._send(400, {"error": "invalid JSON body"})
                return
            err = str(body.get("error", "node failed"))[:300]
            if STATE.requeue_for_fallback(jid, err):
                # Router fallback: another ranked member gets a
                # try in a fresh dispatch thread.
                threading.Thread(target=dispatch,
                                 args=(job,), daemon=True).start()
                self._send(200, {"ok": True, "requeued": True})
                return
            STATE.complete_job(jid, error=err)
            self._send(200, {"ok": True})
            return
        if what == "file":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b""
            STATE.complete_job(
                jid, result={"bytes": len(raw),
                             "content_type": self.headers.get(
                                 "Content-Type")})
            self._send(200, {"ok": True})
            return
        body = self._body()
        if body is None:
            self._send(400, {"error": "invalid JSON body"})
            return
        # Normalize per-kind results; store what the node sent.
        if what == "chat":
            result = {"reply": body.get("reply"),
                      "model": body.get("model")}
        elif what == "stt":
            result = {"transcript": body.get("transcript"),
                      "model": body.get("model")}
        elif what == "link":
            result = {"url": body.get("url")}
        else:
            result = dict(body)
        STATE.complete_job(
            jid, result=result,
            tokens_in=body.get("tokens_in"),
            tokens_out=body.get("tokens_out"))
        self._send(200, {"ok": True})


def _reaper_loop():
    while True:
        time.sleep(30)
        try:
            STATE.reap_overdue()
        except Exception:
            pass


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("POOL_HOST_PORT",
                                               DEFAULT_PORT)))
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=_reaper_loop, daemon=True).start()
    print("void-pool-host v1 listening on %s:%d (local/dev only; "
          "local member %r -> gateway %s; db %s)"
          % (args.host, args.port, LOCAL_MEMBER, LOCAL_GATEWAY,
             POOL_HOST_DB or "memory"),
          flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
