"""Careful client for an old system: one request at a time, rate limited,
retried with backoff, and honest about POSTs whose outcome is unknown."""
import http.client
import json
import random
import time
from urllib.parse import quote, urlsplit

from .net import NotConnected, connect


class ApiError(Exception):
    def __init__(self, message, status=None, body=None, unknown_outcome=False):
        super().__init__(message)
        self.status = status
        self.body = body
        self.unknown_outcome = unknown_outcome  # the POST may have worked


def _items(answer):
    if isinstance(answer, list):
        return answer
    for key in ("bookings", "items", "data", "results"):
        if isinstance(answer.get(key), list):
            return answer[key]
    return []


def _meta(answer):
    """Everything in the answer that is not the list, with nested blocks opened up."""
    out = {}
    if isinstance(answer, dict):
        for k, v in answer.items():
            if isinstance(v, dict):
                out.update({str(a).lower(): b for a, b in v.items()})
            elif not isinstance(v, list) and k != "hotel_time":
                out[k.lower()] = v
    return out


def _is_last(meta, count):
    if meta.get("has_more") is False or meta.get("more") is False or meta.get("has_next") is False:
        return True
    for key in ("total", "total_count", "count_total", "total_bookings"):
        if isinstance(meta.get(key), int) and count >= meta[key]:
            return True
    for key in ("next", "next_page", "next_cursor", "next_url", "next_offset"):
        if key in meta and meta[key] in (None, "", False):
            return True
    pages = meta.get("pages") or meta.get("total_pages") or meta.get("page_count")
    return isinstance(pages, int) and isinstance(meta.get("page"), int) and meta["page"] >= pages


class HotelApi:
    def __init__(self, url, key, rps=4.4, on_time=None, log=None, timeout=6):
        self.base = urlsplit(url)
        self.key = key
        self.gap = 1.0 / rps
        self.on_time = on_time or (lambda t: None)
        self.log = log or (lambda *a, **k: None)
        self.timeout = timeout
        self.conn = None
        self.last = 0.0
        self.headers = {}
        self.lag = 0.3               # recent seconds per answer
        self.page_param = None       # how /bookings wants to be asked for more
        self.page_failures = 0

    # -- plumbing ---------------------------------------------------------
    def _connect(self):
        return connect(self.base, self.timeout, min(3.0, self.timeout))

    def _once(self, method, path, body):
        wait = self.last + self.gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        if self.conn is None:
            self.conn = self._connect()
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "User-Agent": "azzurro-hotel-agent/1.0"}
        payload = None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        try:
            self.conn.request(method, self.base.path + path, payload, headers)
            res = self.conn.getresponse()
            raw = res.read()
        except Exception:
            self.conn.close()
            self.conn = None
            raise
        if res.will_close:
            self.conn.close()
            self.conn = None
        return res.status, dict((k.lower(), v) for k, v in res.getheaders()), raw

    def request(self, method, path, body=None, tries=4):
        error = None
        unknown = False
        for attempt in range(tries):
            pause = min(2.0, 0.25 * 2 ** attempt) * random.uniform(0.7, 1.3)
            began = time.monotonic()
            try:
                status, headers, raw = self._once(method, path, body)
                self.lag = 0.7 * self.lag + 0.3 * (time.monotonic() - began)
            except (OSError, http.client.HTTPException) as e:
                unknown = unknown or (method == "POST" and not isinstance(e, NotConnected))
                self.lag = max(self.lag, time.monotonic() - began)
                error = ApiError(f"{method} {path}: {type(e).__name__} {e}", unknown_outcome=unknown)
                self.log("api_error", method=method, path=path, error=str(error), attempt=attempt)
                time.sleep(pause)
                continue
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeDecodeError):
                data = None
            if isinstance(data, dict) and data.get("hotel_time") is not None:
                self.on_time(data["hotel_time"])
            if 200 <= status < 300 and data is not None:
                self.headers = headers
                return data
            text = raw[:300].decode("utf-8", "replace")
            retryable = status in (408, 425, 429) or status >= 500 or data is None
            # A 5xx or garbled answer to a POST does not prove that nothing happened.
            unknown = unknown or (method == "POST" and (status >= 500 or data is None))
            error = ApiError(f"{method} {path}: HTTP {status} {text}", status, data, unknown)
            self.log("api_error", method=method, path=path, status=status, body=text, attempt=attempt)
            if not retryable:
                raise error
            if status == 429 or status == 503:
                try:
                    pause = max(pause, min(5.0, float(headers.get("retry-after", 0))))
                except ValueError:
                    pass
            time.sleep(pause)
        raise error

    # -- endpoints --------------------------------------------------------
    def status(self):
        return self.request("GET", "/status")

    def rooms(self):
        return self.request("GET", "/rooms")

    def bookings(self):
        """The whole booking report as (list, number of pages).

        The report comes in pages, which the documentation does not mention. The way to
        ask for the next page is taken from the answer, checked by whether new bookings
        come back, and then remembered."""
        answer = self.request("GET", "/bookings")
        found = {str(b.get("booking_id")): b for b in _items(answer)}
        size, pages = len(found), 1
        while size and pages < 40:
            meta = _meta(answer)
            self.log("page", number=pages, bookings=len(_items(answer)), meta=meta,
                     link=self.headers.get("link"))
            if _is_last(meta, len(found)):
                break
            new = None
            for name, query in self._next_queries(meta, self.headers.get("link"), pages, len(found), found):
                try:
                    trial = self.request("GET", "/bookings" + query)
                except ApiError as e:
                    if e.status is None or e.status >= 500 or e.status == 429:
                        raise
                    continue
                fresh = [b for b in _items(trial) if str(b.get("booking_id")) not in found]
                if fresh:
                    self.page_param, new, answer = name, fresh, trial
                    break
            if not new:
                if self.page_param is None:
                    self.page_failures += 1
                break
            found.update({str(b.get("booking_id")): b for b in new})
            pages += 1
        return list(found.values()), pages

    def _next_queries(self, meta, link, page, count, found):
        """Possible addresses of the next page, the most likely first."""
        if link and 'rel="next"' in link.replace("'", '"'):
            url = link.split("<", 1)[-1].split(">", 1)[0]
            if "?" in url:
                yield "link", "?" + url.split("?", 1)[1]
        hints = [(k, v) for k, v in meta.items()
                 if ("next" in k or "cursor" in k or "token" in k) and v not in (None, "", False, True)]
        options = []
        for key, value in hints:
            text = str(value)
            if "?" in text:
                yield "link", "?" + text.split("?", 1)[1]
                continue
            own = key.replace("next_", "").replace("_next", "")
            names = [own] if own != "next" else []
            for name in names + ["page", "after", "cursor", "offset", "next", "start", "from", "token", "page_token"]:
                options.append((name, f"?{name}={quote(text)}"))
        last = list(found)[-1]
        if isinstance(meta.get("page"), int):
            page = meta["page"]                 # pages may be counted from 0
        options += [("page", f"?page={page + 1}"), ("offset", f"?offset={count}"), ("after", f"?after={count}"),
                    ("after", f"?after={quote(last)}"), ("page", f"?page={page}"), ("skip", f"?skip={count}"),
                    ("start", f"?start={count}"), ("cursor", f"?cursor={quote(last)}"),
                    ("limit", "?limit=100"), ("per_page", "?per_page=100"), ("page_size", "?page_size=100")]
        if self.page_param:
            options = [o for o in options if o[0] == self.page_param]
        elif self.page_failures > 2:
            options = []
        seen = set()
        for option in options:
            if option[1] not in seen:
                seen.add(option[1])
                yield option

    def events(self, after):
        return self.request("GET", f"/events?after={after}")

    def assign(self, booking_id, room, tries=4):
        return self.request("POST", "/assign", {"booking_id": booking_id, "room": room}, tries=tries)

    def clean(self, room):
        # Not retried here: the agent looks at /rooms and decides again.
        return self.request("POST", "/clean", {"room": room}, tries=1)

    def repair(self, room):
        return self.request("POST", "/repair", {"room": room}, tries=1)

    def reply(self, message_id, text, topics, escalate):
        return self.request("POST", "/reply", {"message_id": message_id, "text": text,
                                               "topics": topics, "escalate": escalate}, tries=2)
