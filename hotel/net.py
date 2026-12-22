"""HTTP connections for a line that sometimes stalls.

Opening a connection is where a bad line hangs most often, and nothing has been sent at that
point, so it gets a short time limit and is simply tried again. Good connections are kept open
and used again. IPv4 is tried first because a broken IPv6 route looks like a dead line."""
import http.client
import json
import socket
import threading
import time
from urllib.parse import urlsplit

CONNECT = 3.0


class NotConnected(OSError):
    """Nothing was sent: safe to try again, whatever the request was."""


def _dial(address, timeout=None, source_address=None, **_):
    host, port = address[:2]
    error = None
    found = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    for family, kind, proto, _name, target in sorted(found, key=lambda a: a[0] != socket.AF_INET)[:4]:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(target)
            return sock
        except OSError as e:
            error = e
            sock.close()
    raise error or OSError("no address")


def connect(parts, timeout, limit=CONNECT):
    """An open connection to the host of a split URL, whose answers may take `timeout` seconds."""
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=limit)
    conn._create_connection = _dial
    try:
        conn.connect()
    except OSError as e:
        conn.close()
        raise NotConnected(f"could not connect ({type(e).__name__}: {e})") from None
    conn.sock.settimeout(timeout)
    return conn


class Pool:
    def __init__(self):
        self.idle, self.lock = {}, threading.Lock()

    def post_json(self, url, body, headers, timeout):
        """(status, headers, raw bytes). Tries again when the connection could not be opened."""
        parts, end = urlsplit(url), time.monotonic() + timeout
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        payload, error = json.dumps(body).encode(), None
        while True:
            left = end - time.monotonic()
            if left <= 0.3:
                raise error or TimeoutError("no time left")
            conn = self._take(parts.netloc)
            reused = conn is not None
            if not conn:
                try:
                    conn = connect(parts, left, min(CONNECT, left))
                except NotConnected as e:
                    error = e
                    time.sleep(0.1)
                    continue
            try:
                conn.sock.settimeout(max(0.3, end - time.monotonic()))
                conn.request("POST", path, payload, headers)
                res = conn.getresponse()
                raw = res.read()
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                if reused and not isinstance(e, TimeoutError):
                    continue                      # it had been closed while idle
                raise
            if res.will_close:
                conn.close()
            else:
                with self.lock:
                    self.idle.setdefault(parts.netloc, []).append((conn, time.monotonic()))
            return res.status, {k.lower(): v for k, v in res.getheaders()}, raw

    def _take(self, host):
        with self.lock:
            kept = self.idle.get(host, [])
            while kept:
                conn, since = kept.pop()
                if time.monotonic() - since < 25:
                    return conn
                conn.close()
        return None
