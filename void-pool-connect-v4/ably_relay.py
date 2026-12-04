#!/usr/bin/env python3
"""Production Ably realtime relay client for the VOID pool.

Raw Ably realtime protocol (JSON format, v=3) over WSS, built on the
house wsmini.py WebSocket client (stdlib only, proxy-aware via the
https_proxy env vars). No third-party dependencies.

Why this exists: the PoC (poc-2026-12-03/) proved Ably carries the
pool's call-grade audio (Opus frames batched 5-per-message, zero
loss/dup/out-of-order), and the soak proved raw sockets on this proxy
path DIE silently after ~8-42 minutes. So the core feature of this
client is AUTO-RECONNECT with connection recovery: on any socket death
it backs off (1s -> 2s -> 5s -> 10s cap), first tries to RESUME the
Ably connection, and falls back to a fresh connection + re-attach +
presence re-enter. Resume semantics, measured against the real
account: the recover value is the connectionKey ALONE (the legacy
colon form and the JSON context form are both rejected, error 80018);
on a successful resume the connectionId is unchanged, channel
attachments and presence survive server-side, the msgSerial counter
continues, un-ACKed messages re-sent with their original serials are
ACKed and are NOT redelivered to subscribers (server dedupes by
serial), but channel messages published by OTHERS during the outage
are NOT replayed to the resumed client. Un-ACKed messages are also
re-sent after a fresh reconnect (with fresh serials); receivers dedupe
by the (pubId, seq) pair inside each frame record, so a re-send that
duplicates a delivered message is harmless at the application layer.

Protocol facts baked in (all measured against the real account):
  * Production host is realtime.ably.io (the sandbox host only knows
    sandbox apps).
  * The production app REQUIRES a clientId on connect, else the
    connection is rejected with error 40161.
  * Key auth via ?key=..., format=json, echo=false, v=3.

Frame-batch payload format (identical to the PoC harness): one binary
message carries N frame records, each:
  [u8 pubId][u32 seq LE][f64 sendTsMs LE][u16 len LE][opus bytes]
Use encode_batch()/decode_batch() below to build/parse payloads.

Threading: a single reader thread owns the socket receive side; all
sends are serialised under one lock. subscribe() callbacks run on the
reader thread — keep them fast and non-blocking.
"""

import base64
import json
import os
import struct
import threading
import time
import urllib.parse
from collections import deque

from wsmini import WSClient, WSClosed

# Ably realtime protocol action codes.
ACT_HEARTBEAT = 0
ACT_ACK = 1
ACT_NACK = 2
ACT_CONNECT = 3
ACT_CONNECTED = 4
ACT_DISCONNECT = 5
ACT_DISCONNECTED = 6
ACT_CLOSE = 7
ACT_CLOSED = 8
ACT_ERROR = 9
ACT_ATTACH = 10
ACT_ATTACHED = 11
ACT_DETACH = 12
ACT_DETACHED = 13
ACT_PRESENCE = 14
ACT_MESSAGE = 15
ACT_SYNC = 16
ACT_PING = 22
ACT_PONG = 23

# PresenceMessage action codes.
PRES_ABSENT = 0
PRES_PRESENT = 1
PRES_ENTER = 2
PRES_UPDATE = 3
PRES_LEAVE = 4

DEFAULT_KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "ably.key")
REALTIME_HOST = "realtime.ably.io"
INFLIGHT_WINDOW = 32
BACKOFF_STEPS = (1.0, 2.0, 5.0, 10.0)


class RelayError(Exception):
    pass


class _ConnDead(Exception):
    pass


# ----------------------------------------------------------------------
# Frame-batch payload helpers (byte-identical to the PoC harness).
# ----------------------------------------------------------------------
def encode_batch(pub_id, items):
    """items: iterable of (seq, ts_ms, opus_frame_bytes) -> bytes."""
    out = bytearray()
    for seq, ts_ms, frame in items:
        out += struct.pack("<BIdH", pub_id, seq, float(ts_ms), len(frame))
        out += frame
    return bytes(out)


def decode_batch(buf):
    """Yield dicts {pubId, seq, ts, frame} from a batch payload."""
    off = 0
    n = len(buf)
    while off + 15 <= n:
        pub_id, seq, ts, ln = struct.unpack_from("<BIdH", buf, off)
        off += 15
        frame = bytes(buf[off:off + ln])
        off += ln
        yield {"pubId": pub_id, "seq": seq, "ts": ts, "frame": frame}


def load_frames(path):
    """Load the PoC frames.bin format: repeated [u16 LE len][frame]."""
    with open(path, "rb") as f:
        buf = f.read()
    frames = []
    off = 0
    while off + 2 <= len(buf):
        (ln,) = struct.unpack_from("<H", buf, off)
        off += 2
        frames.append(buf[off:off + ln])
        off += ln
    return frames


class _Channel:
    __slots__ = ("name", "want_presence", "attached", "callbacks",
                 "presence_callbacks", "members", "synced",
                 "seen_presence_ids", "seen_presence_order")

    def __init__(self, name, want_presence=False):
        self.name = name
        self.want_presence = want_presence
        self.attached = False
        self.callbacks = []          # fn(channel, name, data_bytes, raw_msg)
        self.presence_callbacks = []  # fn(channel, presence_entry_dict)
        self.members = {}            # clientId -> data (decoded)
        self.synced = False
        self.seen_presence_ids = set()
        self.seen_presence_order = deque()


class AblyRelay:
    """One Ably realtime connection with auto-reconnect + recovery."""

    def __init__(self, client_id, key_file=DEFAULT_KEY_FILE, on_event=None,
                 log=None):
        if not client_id:
            raise RelayError("clientId is required by the production app "
                             "(connect is rejected with 40161 without one)")
        self.client_id = client_id
        with open(key_file, "r") as f:
            self._key = f.read().strip()
        if not self._key:
            raise RelayError("empty key file: %s" % key_file)
        self._on_event = on_event
        self._log = log or (lambda *a: None)

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._ws = None
        self._closed = False
        self._connected = False
        self._reader = None

        # Connection state (per Ably connection epoch).
        self._connection_id = None
        self._connection_key = None     # from CONNECTED.connectionDetails
        self._live = False              # current socket reached CONNECTED
        self._next_msg_serial = 0
        self._saved_recovery = None     # recovery key for the next attempt
        self._heartbeat_interval = 15.0  # seconds; updated from CONNECTED
        self._last_inbound = 0.0

        self._channels = {}             # name -> _Channel
        self._pending = deque()         # items not yet on the wire
        self._unacked = {}              # msgSerial -> item (current epoch)
        self._presence_intent = {}      # channel -> data (for re-enter)

        # Stats for callers/proofs.
        self.stats = {
            "connects": 0, "resumes": 0, "reconnects": 0,
            "sent_messages": 0, "acked_messages": 0, "nacked_messages": 0,
            "resent_messages": 0, "dropped_messages": 0,
            "received_messages": 0, "heartbeats": 0,
            "last_error": None,
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    @property
    def is_connected(self):
        with self._lock:
            return self._connected

    @property
    def connection_id(self):
        with self._lock:
            return self._connection_id

    def connect(self, timeout=30.0):
        """Start the reader/reconnect thread; block until first CONNECTED."""
        with self._lock:
            if self._reader is not None:
                return
            self._reader = threading.Thread(target=self._run,
                                            name="ably-relay-%s" % self.client_id,
                                            daemon=True)
            self._reader.start()
            deadline = time.time() + timeout
            while not self._connected and not self._closed:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RelayError("timed out waiting for Ably CONNECTED "
                                     "(last error: %s)" % self.stats["last_error"])
                self._cond.wait(remaining)

    def close(self):
        with self._lock:
            self._closed = True
            ws = self._ws
            self._cond.notify_all()
        if ws is not None:
            try:
                self._send_raw({"action": ACT_CLOSE})
            except Exception:
                pass
            try:
                ws.close()
            except Exception:
                pass
        if self._reader is not None:
            self._reader.join(timeout=5)

    def attach(self, channel, presence=False):
        ch = self._ensure_channel(channel, presence)
        with self._lock:
            if self._connected and not ch.attached:
                self._send_attach(ch)
        return ch

    def detach(self, channel):
        with self._lock:
            ch = self._channels.get(channel)
            if ch is None:
                return
            if self._connected:
                self._send_raw({"action": ACT_DETACH, "channel": channel})
            ch.attached = False

    def subscribe(self, channel, callback, presence=False):
        ch = self._ensure_channel(channel, presence)
        with self._lock:
            ch.callbacks.append(callback)
            if self._connected and not ch.attached:
                self._send_attach(ch)
        return ch

    def on_presence(self, channel, callback):
        ch = self._ensure_channel(channel, True)
        with self._lock:
            ch.presence_callbacks.append(callback)
            if self._connected and not ch.attached:
                self._send_attach(ch)
        return ch

    def publish(self, channel, data, name="f"):
        """Queue a binary message for publish. Never blocks the caller:
        while disconnected (or the channel is unattached, or the
        in-flight window is full) the message waits in the pending
        queue and is flushed by ACKs / ATTACHED / reconnect."""
        if isinstance(data, str):
            data = data.encode()
        item = {"kind": "message", "channel": channel, "name": name,
                "data": bytes(data), "nacks": 0}
        with self._lock:
            self._ensure_channel_locked(channel)
            self._pending.append(item)
            self._flush_locked()

    # -- presence --------------------------------------------------------
    # Client-sent PRESENCE protocol messages share the msgSerial space
    # with MESSAGE and are ACKed the same way (measured: omitting
    # msgSerial is a fatal protocol error server-side). They therefore
    # travel through the same pending/unacked machinery as publishes.
    def presence_enter(self, channel, data=None):
        with self._lock:
            self._presence_intent[channel] = data
            self._ensure_channel_locked(channel, want_presence=True)
            self._queue_presence_locked(channel, PRES_ENTER, data)

    def presence_update(self, channel, data=None):
        with self._lock:
            if channel in self._presence_intent:
                self._presence_intent[channel] = data
            self._ensure_channel_locked(channel, want_presence=True)
            self._queue_presence_locked(channel, PRES_UPDATE, data)

    def presence_leave(self, channel):
        with self._lock:
            self._presence_intent.pop(channel, None)
            self._ensure_channel_locked(channel, want_presence=True)
            self._queue_presence_locked(channel, PRES_LEAVE, None)

    def presence_get(self, channel):
        """Snapshot of the channel presence set as {clientId: data},
        from the locally maintained member map (SYNC + PRESENCE)."""
        with self._lock:
            ch = self._channels.get(channel)
            if ch is None:
                return {}
            return dict(ch.members)

    # -- test/debug ------------------------------------------------------
    def debug_kill_socket(self):
        """Abruptly drop the underlying TCP socket with NO WebSocket
        close frame — simulates the proxy silently killing the path.
        The reader thread sees EOF and the reconnect machinery fires."""
        with self._lock:
            ws = self._ws
        if ws is not None and ws.sock is not None:
            try:
                ws.sock.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Channel bookkeeping
    # ------------------------------------------------------------------
    def _ensure_channel(self, name, want_presence=False):
        with self._lock:
            return self._ensure_channel_locked(name, want_presence)

    def _ensure_channel_locked(self, name, want_presence=False):
        ch = self._channels.get(name)
        if ch is None:
            ch = _Channel(name, want_presence)
            self._channels[name] = ch
        elif want_presence:
            ch.want_presence = True
        return ch

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------
    def _send_raw(self, obj):
        ws = self._ws
        if ws is None:
            raise _ConnDead("no socket")
        ws.send(json.dumps(obj))

    def _send_attach(self, ch):
        msg = {"action": ACT_ATTACH, "channel": ch.name}
        if ch.want_presence:
            msg["params"] = {
                "modes": "PRESENCE,PUBLISH,SUBSCRIBE,PRESENCE_SUBSCRIBE"}
        self._send_raw(msg)

    def _queue_presence_locked(self, channel, pres_action, data):
        item = {"kind": "presence", "channel": channel,
                "pres_action": pres_action, "data": data, "nacks": 0}
        self._pending.append(item)
        self._flush_locked()

    def _wire_item(self, serial, item):
        """Build the protocol message for a pending/unacked item."""
        if item["kind"] == "presence":
            entry = {"action": item["pres_action"],
                     "clientId": self.client_id}
            enc = self._encode_data(item["data"])
            if enc is not None:
                entry["data"] = enc[0]
                if enc[1]:
                    entry["encoding"] = enc[1]
            return {"action": ACT_PRESENCE, "channel": item["channel"],
                    "msgSerial": serial, "presence": [entry]}
        return {"action": ACT_MESSAGE, "channel": item["channel"],
                "msgSerial": serial,
                "messages": [{
                    "name": item["name"],
                    "data": base64.b64encode(item["data"]).decode(),
                    "encoding": "base64",
                }]}

    @staticmethod
    def _encode_data(data):
        if data is None:
            return None
        if isinstance(data, bytes):
            return base64.b64encode(data).decode(), "base64"
        if isinstance(data, str):
            return data, None
        return json.dumps(data), "json"

    @staticmethod
    def _decode_data(entry):
        data = entry.get("data")
        if data is None:
            return None
        enc = entry.get("encoding") or ""
        if "base64" in enc and isinstance(data, str):
            try:
                return base64.b64decode(data)
            except Exception:
                return data
        if enc == "json" and isinstance(data, str):
            try:
                return json.loads(data)
            except Exception:
                return data
        return data

    def _flush_locked(self):
        """Move pending items onto the wire while the in-flight window
        has room. Caller holds the lock."""
        if not self._connected or self._ws is None:
            return
        while self._pending and len(self._unacked) < INFLIGHT_WINDOW:
            item = self._pending[0]
            ch = self._channels.get(item["channel"])
            if ch is not None and not ch.attached:
                # Publish only once the channel is attached; leave this
                # and everything behind it queued (order preserved).
                return
            self._pending.popleft()
            serial = self._next_msg_serial
            self._next_msg_serial += 1
            self._unacked[serial] = item
            try:
                self._send_raw(self._wire_item(serial, item))
            except Exception as e:
                # Socket died mid-send: put it back and let the reader
                # thread drive the reconnect.
                del self._unacked[serial]
                self._next_msg_serial -= 1
                self._pending.appendleft(item)
                self._note_error("send failed: %r" % (e,))
                self._force_dead()
                return
            self.stats["sent_messages"] += 1

    def _force_dead(self):
        ws = self._ws
        if ws is not None and ws.sock is not None:
            try:
                ws.sock.close()
            except Exception:
                pass

    def _note_error(self, text):
        self.stats["last_error"] = text
        self._log("ably-relay[%s] %s" % (self.client_id, text))

    def _fire_event(self, kind, info):
        if self._on_event is not None:
            try:
                self._on_event(kind, info)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Connection loop (reader thread)
    # ------------------------------------------------------------------
    def _run(self):
        attempt = 0
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                self._connect_once()
                attempt = 0
                self._read_loop()
            except _ConnDead as e:
                self._note_error("connection dead: %s" % (e,))
            except Exception as e:  # handshake failures etc.
                self._note_error("connect failed: %r" % (e,))
            with self._lock:
                # If the dying socket had reached CONNECTED, save the
                # recovery key so the next attempt tries to RESUME.
                # Measured against this frontend (JSON protocol, v=3):
                # the recover value is the connectionKey ALONE — the
                # legacy "<key>:<serial>:<msgSerial>" form and the
                # JSON context form are both rejected with error
                # 80018 ("invalid connection key"). A failed recover
                # attempt never reaches CONNECTED, so it is not
                # re-saved — the next attempt goes fresh.
                if self._live and self._connection_key:
                    self._saved_recovery = self._connection_key
                self._live = False
                self._connected = False
                self._ws = None
                for ch in self._channels.values():
                    ch.synced = False
                self._cond.notify_all()
                if self._closed:
                    return
                self.stats["reconnects"] += 1
            self._fire_event("disconnected", {})
            delay = BACKOFF_STEPS[min(attempt, len(BACKOFF_STEPS) - 1)]
            attempt += 1
            with self._lock:
                self._cond.wait(delay)  # interruptible by close()
                if self._closed:
                    return

    def _connect_once(self):
        q = {
            "key": self._key,
            "clientId": self.client_id,
            "format": "json",
            "echo": "false",
            "v": "3",
        }
        with self._lock:
            recovery = self._saved_recovery
            self._saved_recovery = None  # single use
        if recovery:
            q["recover"] = recovery
        url = "wss://%s/?%s" % (REALTIME_HOST, urllib.parse.urlencode(q))
        ws = WSClient(url, timeout=20)
        ws.connect()
        ws.settimeout(2)
        with self._lock:
            if self._closed:
                try:
                    ws.close()
                except Exception:
                    pass
                raise _ConnDead("closed during connect")
            self._ws = ws
            self._live = False
            self._last_inbound = time.time()

    def _read_loop(self):
        ws = self._ws
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                raw = ws.recv()
            except Exception as e:
                # socket.timeout -> idle check; WSClosed/OSError -> dead.
                if isinstance(e, TimeoutError) or \
                        e.__class__.__name__ in ("TimeoutError", "timeout"):
                    idle = time.time() - self._last_inbound
                    if idle > max(30.0, self._heartbeat_interval * 2 + 10):
                        raise _ConnDead("idle %.0fs (no heartbeat)" % idle)
                    continue
                raise _ConnDead("recv: %r" % (e,))
            self._last_inbound = time.time()
            if isinstance(raw, bytes):
                # JSON protocol is text-framed; ignore stray binary.
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            self._handle(msg)

    # ------------------------------------------------------------------
    # Protocol message handling (reader thread)
    # ------------------------------------------------------------------
    def _handle(self, m):
        action = m.get("action")
        if action == ACT_HEARTBEAT:
            # Server heartbeats are bare {"action": 0} keepalives, sent
            # every ~15 s. They must be consumed SILENTLY: replying
            # makes the server answer with another heartbeat, and the
            # two sides ping-pong at RTT rate (~31/s measured), which
            # destabilises the connection. (The request/response pair
            # in this protocol is PING/PONG, handled below.)
            self.stats["heartbeats"] += 1
            return
        if action == ACT_PING:
            reply = {"action": ACT_PONG}
            if m.get("id") is not None:
                reply["id"] = m["id"]
            try:
                self._send_raw(reply)
            except Exception:
                raise _ConnDead("pong reply failed")
            return
        if action == ACT_CONNECTED:
            self._on_connected(m)
            return
        if action in (ACT_DISCONNECTED, ACT_CLOSED, ACT_ERROR):
            err = m.get("error") or {}
            self._note_error("server action %s: %s" % (
                action, err.get("message") or err))
            raise _ConnDead("server action %s" % action)
        if action == ACT_ACK:
            self._on_ack(m, nack=False)
            return
        if action == ACT_NACK:
            self._on_ack(m, nack=True)
            return
        if action == ACT_ATTACHED:
            with self._lock:
                ch = self._channels.get(m.get("channel"))
                if ch is not None:
                    ch.attached = True
                    if m.get("error"):
                        self._note_error("attach error on %s: %s" % (
                            ch.name, m["error"]))
                    self._flush_locked()
            return
        if action == ACT_DETACHED:
            with self._lock:
                ch = self._channels.get(m.get("channel"))
                if ch is not None:
                    ch.attached = False
                    if m.get("error"):
                        self._note_error("detached %s: %s" % (
                            ch.name, m["error"]))
                    if self._connected and not self._closed:
                        self._send_attach(ch)  # server dropped it; re-attach
            return
        if action == ACT_MESSAGE:
            self._on_messages(m, m.get("messages") or [])
            return
        if action == ACT_PRESENCE:
            self._on_presence(m, m.get("presence") or m.get("messages") or [])
            return
        if action == ACT_SYNC:
            if m.get("presence") is not None:
                self._on_presence(m, m["presence"], sync=True)
            if m.get("messages"):
                self._on_messages(m, m["messages"])
            with self._lock:
                ch = self._channels.get(m.get("channel"))
                if ch is not None:
                    ch.synced = True
            return
        # Unknown actions are ignored (forward compatibility).

    def _on_connected(self, m):
        details = m.get("connectionDetails") or {}
        new_id = m.get("connectionId")
        with self._lock:
            resumed = (self._connection_id is not None
                       and new_id == self._connection_id)
            self._connection_id = new_id
            if details.get("connectionKey"):
                self._connection_key = details["connectionKey"]
            hb = details.get("heartbeatInterval")
            if hb:
                self._heartbeat_interval = hb / 1000.0 if hb > 1000 else float(hb)
            if m.get("error"):
                self._note_error("CONNECTED with error: %s" % (m["error"],))
            self._connected = True
            self._live = True
            self.stats["connects"] += 1
            if resumed:
                self.stats["resumes"] += 1
            self._last_inbound = time.time()

            if resumed:
                # Channels stay attached server-side; re-send un-ACKed
                # messages with their ORIGINAL msgSerials.
                for serial in sorted(self._unacked):
                    item = self._unacked[serial]
                    try:
                        self._send_raw(self._wire_item(serial, item))
                        self.stats["resent_messages"] += 1
                    except Exception:
                        self._force_dead()
                        break
            else:
                # Fresh connection: msgSerial restarts at 0. Un-ACKed
                # messages go back to the front of the pending queue
                # (order preserved) and get fresh serials on flush.
                if self._unacked:
                    items = [self._unacked[s] for s in sorted(self._unacked)]
                    self._unacked.clear()
                    for item in reversed(items):
                        self._pending.appendleft(item)
                    self.stats["resent_messages"] += len(items)
                self._next_msg_serial = 0
                for ch in self._channels.values():
                    ch.attached = False
                    ch.members = {}
                    ch.synced = False
                    self._send_attach(ch)
                for channel, data in list(self._presence_intent.items()):
                    self._queue_presence_locked(channel, PRES_ENTER, data)
            self._flush_locked()
            self._cond.notify_all()
        self._fire_event("connected",
                         {"connectionId": new_id, "resumed": resumed})

    def _on_ack(self, m, nack):
        serial = m.get("msgSerial")
        count = m.get("count", 1)
        if serial is None:
            return
        with self._lock:
            if not nack:
                for s in range(serial, serial + count):
                    if self._unacked.pop(s, None) is not None:
                        self.stats["acked_messages"] += 1
            else:
                self.stats["nacked_messages"] += count
                self._note_error("NACK serial=%s count=%s error=%s" % (
                    serial, count, m.get("error")))
                retry = []
                for s in range(serial, serial + count):
                    item = self._unacked.pop(s, None)
                    if item is not None:
                        item["nacks"] += 1
                        if item["nacks"] >= 3:
                            self.stats["dropped_messages"] += 1
                        else:
                            retry.append(item)
                for item in reversed(retry):
                    self._pending.appendleft(item)
            self._flush_locked()

    def _on_messages(self, m, messages):
        channel = m.get("channel")
        with self._lock:
            ch = self._channels.get(channel)
            callbacks = list(ch.callbacks) if ch is not None else []
        for msg in messages:
            self.stats["received_messages"] += 1
            data = self._decode_data(msg)
            if isinstance(data, str):
                data = data.encode()
            for cb in callbacks:
                try:
                    cb(channel, msg.get("name"), data, msg)
                except Exception as e:
                    self._note_error("subscribe callback error: %r" % (e,))

    def _on_presence(self, m, entries, sync=False):
        channel = m.get("channel")
        with self._lock:
            ch = self._channels.get(channel)
            if ch is None:
                return
            callbacks = list(ch.presence_callbacks)
            for entry in entries:
                cid = entry.get("clientId")
                if cid is None:
                    continue
                # The server delivers each presence message twice when
                # the channel is attached with both PRESENCE and
                # PRESENCE_SUBSCRIBE modes (measured). Dedupe by the
                # entry id, like ably-js does internally.
                eid = entry.get("id")
                if eid is not None:
                    if eid in ch.seen_presence_ids:
                        continue
                    ch.seen_presence_ids.add(eid)
                    ch.seen_presence_order.append(eid)
                    while len(ch.seen_presence_order) > 1024:
                        ch.seen_presence_ids.discard(
                            ch.seen_presence_order.popleft())
                # Member-map rule (measured against the live server,
                # 7 cases): the broadcast ACTION is not a reliable
                # state signal — a leave after an update is broadcast
                # as ENTER with no data, a re-enter can arrive as
                # LEAVE carrying the new data, and a connection death
                # is notified as UPDATE with no data. The DATA field
                # is the reliable signal in every observed case:
                # entry carries data -> member present with that data;
                # entry carries no data -> member is gone.
                if entry.get("data") is not None:
                    ch.members[cid] = self._decode_data(entry)
                else:
                    ch.members.pop(cid, None)
                for cb in callbacks:
                    try:
                        cb(channel, entry)
                    except Exception:
                        pass
            if sync:
                ch.synced = True
