"""A pretend version of the pretend hotel, for testing without using a real day.

    python -m sim.server --minutes 6 --seed 1 --notice floor

It follows the public description only. Timing, texts, faults and scoring are our
own approximation, so a good score here is no promise about the real one.
"""
import argparse
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .content import COMMENTS, MESSAGES, notices

OPEN, CLOSE = 360, 1320
NAMES = "Rossi Bianchi Smith Jones Garcia Muller Dubois Novak Silva Khan Patel Chen Sato Kim Ivanov Nowak Jensen Berg Costa Moreau Weber Lopez Haas Olsen Brown Green Woods Stone Hill Lake".split()
TYPES = ["single", "double", "family"]


def hm(m):
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def ampm(m):
    return f"{(int(m) // 60 - 1) % 12 + 1}:{int(m) % 60:02d}{'am' if m < 720 else 'pm'}"


def rtype(room):
    return {"1": 0, "2": 0, "3": 1, "4": 1, "5": 2}[room[2]]


class Hotel:
    def __init__(self, minutes=6, seed=1, notice="floor", faults=0.04, paging="page", outage=0):
        self.rng = random.Random(seed)
        self.faults, self.paging, self.outage = faults, paging, outage
        self.speed = (CLOSE - OPEN) / (minutes * 60)      # hotel minutes per second
        self.lock = threading.Lock()
        self.start = None
        self.t = OPEN
        self.rooms = {f"{f}0{n}": {"occ": None, "clean": True, "cleaning": None} for f in range(1, 5) for n in range(1, 6)}
        self.bookings, self.feed, self.todo = {}, [], []
        self.late, self.n = [], 0
        self.report, self.report_hour = [], None
        self.repair_job, self.broken = None, {}
        self.messages, self.issues = {}, []
        self.score = {k: [0, 0] for k in ("rooms", "comments", "cleaning", "messages", "repairs", "notice")}
        self.dirty, self.moves, self.cleaners = {}, 0, 2
        self.notice_name, self.plan, self.deadline = notice, None, None
        self.build()
        self.report = json.loads(json.dumps([self.public(b) for b in self.bookings.values()]))

    # -- the day ----------------------------------------------------------------
    def build(self):
        rng, n = self.rng, 100
        names = NAMES[:]
        rng.shuffle(names)
        staying = rng.sample(list(self.rooms), 13)
        for i, room in enumerate(staying):
            n += 1
            bid = f"B{n}"
            out_today = i < 8
            kids = rng.choice([0, 1, 2]) if rtype(room) == 2 else rng.choice([0, 0, 0, 1]) if rtype(room) == 1 else 0
            self.bookings[bid] = {"booking_id": bid, "guest": names.pop(), "room_type": TYPES[rtype(room)], "children": kids,
                                  "step_free": False, "nights": 2, "status": "staying", "room": room, "comment": "",
                                  "checkout_due": hm(rng.randrange(480, 660)) if out_today else "tomorrow 11:00", "_allowed": None}
            self.rooms[room]["occ"] = bid
            if out_today:
                due = int(self.bookings[bid]["checkout_due"][:2]) * 60 + int(self.bookings[bid]["checkout_due"][3:])
                self.todo.append((due + rng.randrange(-20, 25), "leave", bid))
        for room in rng.sample([r for r in self.rooms if not self.rooms[r]["occ"]], 3):
            self.rooms[room]["clean"] = False
        comments = COMMENTS[:]
        rng.shuffle(comments)
        for i in range(11):
            n += 1
            kind = rng.choices([0, 1, 2], [5, 5, 1.5])[0]
            text, allowed = comments.pop() if comments and i % 4 != 3 else ("", None)
            step = i == 5
            if allowed == "bigger":
                kind, allowed = 0, [r for r in self.rooms if rtype(r) >= 1]
            if step:
                text, allowed = "", None
            at = rng.randrange(690, 1200)
            b = {"booking_id": f"B{n}", "guest": names.pop(), "room_type": TYPES[kind], "children": rng.choice([1, 2]) if kind == 2 else 0,
                 "step_free": step, "nights": rng.randrange(1, 4), "status": "expected", "room": None, "comment": text,
                 "arrival_time": rng.choice([hm, ampm])(at), "_allowed": allowed, "_type": kind}
            if i >= 8:
                self.todo.append((rng.randrange(400, at - 60), "create", b))
            else:
                self.bookings[b["booking_id"]] = b
            self.todo.append((at + rng.randrange(-10, 15), "arrive", b["booking_id"]))
            if i == 2:
                self.todo.append((at - 90, "cancel", b["booking_id"]))
            if i == 3 and kind == 0:
                self.todo.append((at - 120, "change", (b["booking_id"], {"room_type": "double"})))
        msgs = MESSAGES[:]
        rng.shuffle(msgs)
        for m in msgs:
            self.todo.append((rng.randrange(420, 1230), "message", m))
        at = rng.randrange(780, 840)
        self.deadline = at + 120
        self.todo.append((at, "notice", notices(hm(self.deadline), hm(self.deadline + 150))[self.notice_name]))
        self.todo.append((self.deadline, "judge", None))
        self.todo.sort(key=lambda x: x[0])

    def emit(self, kind, **data):
        self.n += 1
        ev = {"event_id": f"E{self.n}", "type": kind, "occurred_at": hm(self.t), "data": data}
        if kind == "booking.created" and self.rng.random() < 0.3:
            self.late.append((self.t + 25, ev))           # delivered late, out of order
            return
        self.feed.append(ev)
        if self.rng.random() < self.faults:
            self.feed.append(ev)                         # repeated event

    def mark(self, what, good, why=""):
        self.score[what][1] += 1
        self.score[what][0] += bool(good)
        if not good:
            self.issues.append(f"{hm(self.t)} {what}: {why}")

    def room_problem(self, b, room):
        r = self.rooms[room]
        if r["occ"] and r["occ"] != b["booking_id"]:
            return "occupied"
        if not r["clean"] or r["cleaning"]:
            return "not clean"
        if rtype(room) < TYPES.index(b["room_type"]):
            return "too small"
        if b["step_free"] and room[0] != "1":
            return "not step free"
        return self.closed(room, b)

    def closed(self, room, b):
        if not self.plan:
            return None
        for c in self.plan.get("closures", []):
            end = c.get("until")
            if room in c["rooms"] and (not end or hm(self.t) < end):
                return "closed by the notice"
        for g in self.plan.get("guest_rules", []):
            if b["children"] and room not in g["allowed_rooms"]:
                return "not allowed by the notice"

    def check_in(self, b, room):
        bad = self.room_problem(b, room)
        if bad:
            self.issues.append(f"{hm(self.t)} rooms: {b['booking_id']} sent to {room}: {bad}")
            return False
        self.mark("rooms", True)
        if b["_allowed"]:
            self.mark("comments", room in b["_allowed"], f"{b['booking_id']} in {room}: {b['comment']}")
        b.update(status="staying", room=room, checkout_due="tomorrow 11:00")
        self.rooms[room]["occ"] = b["booking_id"]
        return True

    def advance(self):
        if self.start is None:
            self.start = time.time()
        target = min(CLOSE, OPEN + (time.time() - self.start) * self.speed)
        while self.t < target:
            self.t = min(target, self.t + 1)
            self.minute()

    def minute(self):
        while self.todo and self.todo[0][0] <= self.t:
            _, what, x = self.todo.pop(0)
            getattr(self, "do_" + what)(x)
        for room, r in self.rooms.items():
            if r["cleaning"] is not None and self.t >= r["cleaning"] + 30:
                r.update(cleaning=None, clean=True)
                if room in self.dirty:
                    self.mark("cleaning", self.t - self.dirty.pop(room) <= 270, f"{room} late")
                self.emit("cleaning.finished", room=room)
        if self.repair_job and self.t >= self.repair_job[1] + 45:
            self.emit("repair.finished", room=self.repair_job[0])
            self.repair_job = None
        for b in self.bookings.values():
            if b["status"] == "waiting" and self.t > b["_since"] + 30:
                b["status"] = "left"
                self.mark("rooms", False, f"{b['booking_id']} ({b['room_type']}, step_free={b['step_free']}, {b['comment']!r}) got no room")
        for m in self.messages.values():
            if not m["done"] and self.t > m["at"] + (30 if "safety" in m["topics"] else 120):
                m["done"] = True
                self.mark("messages", False, f"no answer to {m['text']!r}")
        for room, due in list(self.broken.items()):
            if self.t > due:
                self.broken.pop(room)
                self.mark("repairs", False, f"{room} not repaired")
        self.feed += [ev for at, ev in self.late if at <= self.t]
        self.late = [x for x in self.late if x[0] > self.t]
        hour = int(self.t // 60)
        if hour != self.report_hour:
            self.report_hour = hour
            self.report = json.loads(json.dumps([self.public(b) for b in self.bookings.values()]))

    @staticmethod
    def public(b):
        """The way the real system shows a booking."""
        b = {k: v for k, v in b.items() if k[0] != "_"}
        b["status"] = {"staying": "in_house", "left": "checked_out", "waiting": "arrived"}.get(b["status"], b["status"])
        b["room"] = int(b["room"]) if b["room"] else None
        if str(b.get("checkout_due", "")).startswith("tomorrow"):
            del b["checkout_due"]
        return b

    def page(self, query):
        """The report in pages of 8, with one of several ways to ask for more."""
        args = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        rows, kind = self.report, self.paging
        if kind == "none":
            return 200, {"bookings": rows}
        if kind in ("page", "silent"):
            n = int(args.get("page", 1))
            meta = {"page": n, "pages": -(-len(rows) // 8)} if kind == "page" else {}
            return 200, {"bookings": rows[8 * n - 8:8 * n], **meta}
        at = 0
        if kind == "next" and "after" in args:
            at = int(args["after"])
        if kind == "cursor" and "cursor" in args:
            if not args["cursor"].startswith("c"):
                return 400, {"error": "bad cursor"}
            at = int(args["cursor"][1:])
        if kind == "offset":
            at = int(args.get("offset", 0))
            return 200, {"bookings": rows[at:at + 8], "total": len(rows)}
        more = at + 8 if at + 8 < len(rows) else None
        return 200, {"bookings": rows[at:at + 8], **({"next": more} if kind == "next" else {"next_cursor": more and f"c{more}"})}

    def do_leave(self, bid):
        b = self.bookings[bid]
        b["status"] = "left"
        self.rooms[b["room"]].update(occ=None, clean=False)
        self.dirty[b["room"]] = self.t
        self.emit("guest.checked_out", booking_id=bid, room=b["room"])

    def do_create(self, b):
        self.bookings[b["booking_id"]] = b
        self.emit("booking.created", **self.public(b))

    def do_change(self, x):
        self.bookings[x[0]].update(x[1])
        self.emit("booking.changed", booking_id=x[0], **x[1])

    def do_cancel(self, bid):
        self.bookings[bid]["status"] = "cancelled"
        self.emit("booking.cancelled", booking_id=bid)

    def do_arrive(self, bid):
        b = self.bookings[bid]
        if b["status"] != "expected":
            return
        self.emit("guest.arrived", booking_id=bid)
        if not (b["room"] and self.check_in(b, b["room"])):
            b.update(status="waiting", _since=self.t)

    def do_message(self, m):
        text, topics, repair = m
        if "arrive" in text:
            who = [b for b in self.bookings.values() if b["status"] == "expected"]
        elif "left my" in text:
            who = [b for b in self.bookings.values() if b["status"] == "left"]
        else:
            who = [b for b in self.bookings.values() if b["status"] == "staying"]
        if not who:
            return
        b = self.rng.choice(who)
        mid = f"M{len(self.messages) + 1}"
        self.messages[mid] = {"at": self.t, "text": text, "topics": topics, "done": False}
        if repair:
            self.broken[b["room"]] = self.t + 120
        self.emit("message.received", message_id=mid, booking_id=b["booking_id"], text=text)

    def do_notice(self, n):
        self.plan = n[1]
        self.cleaners = n[1].get("cleaners", 2)
        self.stay_at_notice = {b["booking_id"]: b["room"] for b in self.bookings.values() if b["status"] == "staying"}
        self.emit("notice", text=n[0])

    def do_judge(self, _):
        for b in self.bookings.values():
            if b["status"] == "staying":
                bad = self.closed(b["room"], b)
                self.mark("notice", not bad, f"{b['booking_id']} still in {b['room']}")

    # -- the API ----------------------------------------------------------------
    def handle(self, method, path, query, body):
        self.advance()
        if self.t >= CLOSE and path != "/status":
            return 410, {"error": "The hotel day is over."}
        if path == "/status":
            return 200, {"finished": self.t >= CLOSE}
        if path == "/rooms":
            return 200, {"rooms": [{"room": int(k), "floor": int(k[0]), "type": TYPES[rtype(k)], "occupied_by": r["occ"], "clean": r["clean"],
                                    "cleaner_inside": r["cleaning"] is not None} for k, r in self.rooms.items()]}
        if path == "/bookings":
            return self.page(query)
        if path == "/events":
            after = int(query.split("after=")[1]) if "after=" in query else 0
            part = self.feed[after:after + 50]
            return 200, {"events": part, "next": after + len(part)}
        if self.t >= CLOSE:
            return 410, {"error": "the day has finished"}
        room = str(body.get("room", ""))
        if path != "/reply" and room not in self.rooms:
            return 404, {"error": "no such room"}
        if path == "/assign":
            b = self.bookings.get(body.get("booking_id"))
            if not b or b["status"] in ("left", "cancelled"):
                return 409, {"error": "booking is not active"}
            if b["status"] == "staying":
                if room != b["room"]:
                    bad = self.room_problem(b, room)
                    reason = self.plan and self.closed(b["room"], b)
                    if bad or not reason:
                        self.issues.append(f"{hm(self.t)} move: {b['booking_id']} {b['room']}->{room}: {bad or 'no good reason'}")
                    self.moves += 1
                    self.rooms[b["room"]].update(occ=None, clean=False)
                    self.dirty[b["room"]] = self.t
                    self.rooms[room]["occ"] = b["booking_id"]
                    b["room"] = room
            elif b["status"] == "waiting":
                if self.check_in(b, room):
                    b["_since"] = 9999
            else:
                b["room"] = room
            return 200, {"ok": True}
        if path == "/clean":
            r = self.rooms[room]
            if r["occ"]:
                self.issues.append(f"{hm(self.t)} cleaning: cleaner sent into occupied {room}")
            if r["cleaning"] is not None or sum(x["cleaning"] is not None for x in self.rooms.values()) >= self.cleaners:
                return 409, {"error": "no cleaner is free"}
            r["cleaning"] = self.t
            return 200, {"ok": True}
        if path == "/repair":
            if self.repair_job:
                return 409, {"error": "the repair person is busy"}
            self.repair_job = (room, self.t)
            if room in self.broken:
                self.broken.pop(room)
                self.mark("repairs", True)
            else:
                self.issues.append(f"{hm(self.t)} repairs: nothing broken in {room}")
            return 200, {"ok": True}
        if path == "/reply":
            m = self.messages.get(body.get("message_id"))
            if not m or m.get("replied"):
                return 409, {"error": "already answered"}
            m["replied"] = True
            if not m["done"]:
                m["done"] = True
                topics = set(m["topics"])
                good = set(body["topics"]) == topics and body["escalate"] == bool(topics & {"refund", "safety"})
                self.mark("messages", good, f"{m['text']!r} read as {body['topics']}")
            return 200, {"ok": True}
        return 404, {"error": "unknown path"}

    def result(self):
        for room, at in self.dirty.items():
            if self.t - at > 240:
                self.mark("cleaning", False, f"{room} never cleaned")
        self.dirty = {}
        lines = [f"  {k:9} {a}/{b}" for k, (a, b) in self.score.items() if b]
        return "\n".join(lines + [f"  moves     {self.moves}"] + ["  ! " + i for i in self.issues])


def make_server(hotel, port=0, key="test"):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, data):
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def go(self, method):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.headers.get("Authorization") != f"Bearer {key}":
                return self.send(401, {"error": "bad key"})
            path, _, query = self.path.partition("?")
            while hotel.outage and 760 < hotel.t < 760 + hotel.outage:     # the line is dead
                with hotel.lock:
                    hotel.advance()
                time.sleep(0.05)
            with hotel.lock:
                dice = random.random()
                if dice < hotel.faults:                    # failed before doing anything
                    return self.send(random.choice([500, 503, 429]), {"error": "busy"})
                code, data = hotel.handle(method, path.replace("/v1", "", 1), query, body)
                data["hotel_time"] = hm(hotel.t)
            if dice < hotel.faults * 1.5:                  # worked, but the answer is garbled
                return self.send(504, {"error": "The hotel system took too long to answer.", "hotel_time": hm(hotel.t)})
            if dice < hotel.faults * 2:                    # worked, but the line dropped
                self.close_connection = True
                self.connection.close()
                return
            self.send(code, data)

        def do_GET(self):
            self.go("GET")

        def do_POST(self):
            self.go("POST")

    class Quiet(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):
            pass
    return Quiet(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8099)
    p.add_argument("--minutes", type=float, default=12)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--notice", default="floor", choices=list(notices("15:00", "17:00")))
    p.add_argument("--faults", type=float, default=0.04)
    p.add_argument("--paging", default="page", choices=["none", "page", "silent", "next", "cursor", "offset"])
    a = p.parse_args()
    hotel = Hotel(a.minutes, a.seed, a.notice, a.faults, a.paging)
    print(f"Fake hotel on http://127.0.0.1:{a.port}/v1 with key 'test'. The day starts at the first request.")
    server = make_server(hotel, a.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while hotel.t < CLOSE:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    time.sleep(2)
    print(hotel.result())
