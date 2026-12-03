#!/usr/bin/env python3
"""Minimal stdlib WebSocket client (RFC 6455) over the sandbox HTTP proxy.

Why hand-rolled: websocket-client 1.9.2 stalls on this proxy's CONNECT
flow (TLS handshake timeout, proven 2026-11-10), while a manual
CONNECT + TLS + upgrade completes in ~0.5 s. Stdlib only = no pip
dependency to lose on VM replacement.

Client frames are masked (required); server frames are not. Handles
text/binary/ping/close. Not a general library — just what the poller
and the hold-open test need.
"""
import base64
import os
import socket
import ssl
import struct
import urllib.parse


class WSClosed(Exception):
    pass


class WSClient:
    def __init__(self, url, headers=None, timeout=20):
        self.url = url
        self.headers = headers or {}
        self.timeout = timeout
        self.sock = None
        self._buf = b""

    # -- connection -----------------------------------------------------
    def connect(self):
        u = urllib.parse.urlparse(self.url)
        host = u.hostname
        port = u.port or (443 if u.scheme == "wss" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        raw = self._open_tcp(host, port)
        if u.scheme == "wss":
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            "GET %s HTTP/1.1" % path,
            "Host: %s" % host,
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: %s" % key,
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in self.headers.items():
            lines.append("%s: %s" % (k, v))
        raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = raw.recv(4096)
            if not chunk:
                raise WSClosed("eof during upgrade")
            resp += chunk
        head, _, rest = resp.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0].decode("latin1")
        if "101" not in status:
            raise WSClosed("upgrade refused: %s" % status)
        self.sock = raw
        self._buf = rest
        return self

    def _open_tcp(self, host, port):
        proxy = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
                 or os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY"))
        if not proxy:
            return socket.create_connection((host, port), timeout=self.timeout)
        p = urllib.parse.urlparse(proxy)
        s = socket.create_connection((p.hostname, p.port or 3128),
                                     timeout=self.timeout)
        auth = ""
        if p.username:
            cred = "%s:%s" % (urllib.parse.unquote(p.username),
                              urllib.parse.unquote(p.password or ""))
            auth = "Proxy-Authorization: Basic %s\r\n" % base64.b64encode(
                cred.encode()).decode()
        s.sendall(("CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n%s\r\n" % (
            host, port, host, port, auth)).encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                raise WSClosed("eof during proxy CONNECT")
            resp += chunk
        status = resp.split(b"\r\n")[0].decode("latin1")
        if "200" not in status:
            s.close()
            raise WSClosed("proxy CONNECT refused: %s" % status)
        return s

    # -- framing --------------------------------------------------------
    def _read(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSClosed("eof")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self):
        """Return the next complete text/binary payload (str for text).

        Reassembles fragmented messages (RFC 6455 section 5.4): a
        data frame with FIN clear is followed by continuation frames
        (opcode 0x0) until one arrives with FIN set; only then is the
        joined payload returned. Control frames (ping/close) may
        arrive mid-message and are handled without losing the parts
        collected so far. (Fix 2026-11-29: the original returned the
        first fragment as a whole message, truncating any job the
        door sent fragmented — large chat jobs died as
        "Unterminated string" JSON errors in the pool node.)
        """
        parts = []
        msg_opcode = None
        while True:
            b1, b2 = self._read(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln) if ln else b""
            if opcode == 0x9:            # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0x8:
                raise WSClosed("close frame from server")
            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                parts = [payload]
            elif opcode == 0x0 and msg_opcode is not None:
                parts.append(payload)
            else:
                # stray continuation or other control frame: ignore
                continue
            if fin:
                data = b"".join(parts)
                return (data.decode("utf-8", "replace")
                        if msg_opcode != 0x2 else data)

    def _send_frame(self, opcode, payload):
        if isinstance(payload, str):
            payload = payload.encode()
        mask = os.urandom(4)
        ln = len(payload)
        if ln < 126:
            head = struct.pack("BB", 0x80 | opcode, 0x80 | ln)
        elif ln < 65536:
            head = struct.pack(">BBH", 0x80 | opcode, 0x80 | 126, ln)
        else:
            head = struct.pack(">BBQ", 0x80 | opcode, 0x80 | 127, ln)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(head + mask + masked)

    def send(self, text):
        self._send_frame(0x1, text)

    def settimeout(self, t):
        if self.sock:
            self.sock.settimeout(t)

    def close(self):
        try:
            if self.sock:
                self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.sock = None
