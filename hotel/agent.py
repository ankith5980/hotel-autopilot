"""The main loop: look, think, act, about once a second."""
import json
import time
from concurrent.futures import ThreadPoolExecutor

from . import rules
from .api import ApiError
from .brain import clean_plan, template_reply
from .clock import CLOSE, Clock, hhmm
from .planner import CLEAN_TIME, PATIENCE, Need, Planner, Rulebook
from .state import State, rank

GIVE_ROOM_AHEAD = 90      # hand out rooms this many minutes before arrival
REPAIR_TIME = 45


class Agent:
    def __init__(self, api, brain, store, say=print, tick=0.8):
        self.api, self.brain, self.store, self.say = api, brain, store, say
        self.tick_time = tick
        self.clock = Clock()
        api.on_time = self.clock.update
        self.pool = ThreadPoolExecutor(8)
        self.reset()

    def reset(self):
        self.clock.reset()
        self.state = State(self.clock)
        self.rules = Rulebook(self.clock)
        self.planner = Planner(self.state, self.rules)
        self.cursor = 0
        self.report_hour = None
        self.report_at = 0.0
        self.jobs = []                 # (kind, key, future)
        self.requests = {}             # booking_id -> room request from the comment
        self.message_requests = {}     # booking_id -> room request from a message
        self.comment_seen = {}
        self.arrival_hint = {}         # booking_id -> arrival time from a message
        self.messages = {}             # message_id -> {...}
        self.notice_tries = {}
        self.by_hand = set()           # notices that a person has dealt with
        self.new_notices = []          # (event_id, text) not yet given to the reader
        self.repairs = []              # {room, due, why, state, started}
        self.dirty_since = {}
        self.clean_sent = {}           # room -> minute, until /rooms shows it
        self.waiting_since = {}
        self.assign_time = {}
        self.assign_retry = {}
        self.gave_up = set()
        self.refused = {}              # booking_id -> rooms that did not work for a waiting guest
        self.notice_arrival = {}       # booking_id -> arrival time given by a notice
        self.report_size = None
        self.rooms_logged = None
        self.pinned = {}               # rooms chosen by hand
        self.deadline_cleans = {}
        self.warned = set()
        self.last_plan = None

    # ------------------------------------------------------------------ main
    def run(self):
        self.wait_for_day()
        self.restore()
        next_status, refused = time.monotonic() + 5, 0
        while True:
            started = time.monotonic()
            try:
                self.step()
            except ApiError as e:
                self.note("warn", f"hotel system: {e}")
            except Exception as e:          # one bad record must not stop the hotel
                self.note("error", f"{type(e).__name__}: {e}")
                self.store.trace()
            if time.monotonic() > next_status or (self.clock.now or 0) >= CLOSE:
                next_status = time.monotonic() + 5
                try:
                    if self.finished(self.api.status()):
                        break
                    refused = 0
                except ApiError as e:
                    refused += 1
                    if refused > 5 and (self.clock.now or 0) >= CLOSE - 5 and e.status:
                        break                     # the day is over and the door is shut
            time.sleep(max(0.05, self.tick_time - (time.monotonic() - started)))
        self.summary()

    @staticmethod
    def finished(s):
        for k in ("finished", "done", "day_finished", "is_finished", "ended", "complete", "completed", "over"):
            if isinstance(s.get(k), bool):
                return s[k]
        word = " ".join(str(s.get(k, "")) for k in ("status", "state", "day", "phase")).lower()
        if any(w in word for w in ("not", "unfinished", "running", "progress")):
            return False
        return any(w in word for w in ("finish", "ended", "done", "complete", "closed", "over"))

    def wait_for_day(self):
        told = False
        log, self.api.log = self.api.log, lambda *a, **k: None     # do not fill the log while waiting
        try:
            self._wait(told)
        finally:
            self.api.log = log

    def _wait(self, told):
        while True:
            try:
                s = self.api.status()
                self.store.log("status", answer=s)
                if not self.finished(s) and self.clock.now is not None and self.clock.now < CLOSE:
                    self.say(f"The day is running, hotel time {hhmm(self.clock.now)}.")
                    return
                why = f"status says {json.dumps(s)[:120]}"
            except ApiError as e:
                if e.status in (401, 403):
                    raise SystemExit(f"The hotel refused the key. Check HOTEL_KEY in .env. ({e})")
                why = str(e)[:160]
            if not told:
                self.say(f"Waiting for a day to start. Press the start button on the page now. ({why})")
                told = True
            self.clock.reset()
            time.sleep(1)

    def step(self):
        self.read_events()
        self.state.set_rooms(self.api.rooms())
        self.read_report()
        self.state.rebuild()
        self.collect()
        self.commands()
        self.read_notices()
        self.ask_about_comments()
        self.watch()
        self.act()
        self.store.save(self)

    # --------------------------------------------------------------- reading
    def read_events(self):
        while True:
            answer = self.api.events(self.cursor)
            events = answer.get("events") or []
            for ev in events:
                if self.state.add_event(ev):
                    self.store.log("event", event=ev)
                    self.on_event(ev)
            nxt = answer.get("next")
            moved = nxt is not None and nxt != self.cursor
            if moved:
                self.cursor = nxt
            if not moved or len(events) < 50:
                return

    def on_event(self, ev):
        kind, data = ev.get("type"), ev.get("data") or {}
        at = self.clock.parse(ev.get("occurred_at"))
        at = self.clock.now if at is None else at
        bid = str(data.get("booking_id")) if data.get("booking_id") is not None else None
        room = str(data["room"]) if data.get("room") is not None else None
        if kind == "message.received":
            mid = str(data.get("message_id"))
            self.messages.setdefault(mid, {"id": data.get("message_id"), "booking": bid, "at": at,
                                           "text": str(data.get("text") or ""), "state": "new"})
            self.note("message", f"{bid}: {data.get('text')}")
        elif kind == "notice":
            self.note("NOTICE", str(data.get("text")))
            self.new_notices.append((str(ev.get("event_id")), str(data.get("text"))))
        elif kind == "guest.arrived" and bid:
            self.waiting_since[bid] = at
            self.note("arrived", f"{bid}")
        elif kind == "guest.checked_out" and room:
            self.dirty_since[room] = at
            self.note("left", f"{bid} from {room}")
        elif kind == "cleaning.finished" and room:
            self.clean_sent.pop(room, None)
            self.dirty_since.pop(room, None)
        elif kind == "repair.finished" and room:
            for r in self.repairs:
                if r["room"] == room and r["state"] == "active":
                    r["state"] = "done"
        elif kind in ("booking.changed", "booking.cancelled", "booking.created"):
            self.note(kind, json.dumps(data, ensure_ascii=False)[:200])

    def read_report(self):
        now = self.clock.now
        hour = None if now is None else (now - 1) // 60
        gap = time.monotonic() - self.report_at
        due = (hour != self.report_hour and gap > 2) or gap > 60
        if due and self.api.lag > 1.5 and gap < 90:
            due = False                          # slow line: guests first, paperwork later
        if not self.state.report or due:
            bookings, pages = self.api.bookings()
            self.state.set_report(bookings)
            self.report_hour, self.report_at = hour, time.monotonic()
            self.store.log("report", pages=pages, bookings=bookings)
            self.store.log("rooms", rooms=[vars(r) for r in self.state.rooms.values()])
            if self.report_size is None:
                self.state.rebuild()
                self.note("report", f"{len(bookings)} bookings read from {pages} page(s)")
                missing = self.state.strangers()
                if missing:
                    self.note("CHECK", f"THE BOOKING LIST IS INCOMPLETE: nobody known in rooms {', '.join(missing)}")
                else:
                    self.note("report", "every occupied room matches a booking: the list is complete")
            self.report_size = len(bookings)

    # ------------------------------------------------------- understanding
    def layout(self):
        return {r.room: {"floor": r.floor, "type": r.type} for r in self.state.rooms.values()}

    def guest_list(self, full=False):
        keep = [b for b in self.state.bookings.values() if b.status not in ("left", "cancelled")]
        if not full:
            return {b.id: b.guest for b in keep}
        return [{"booking_id": b.id, "guest": b.guest, "room_type": b.room_type, "children": b.children,
                 "step_free": b.step_free, "status": b.status, "room": b.room, "arrival": hhmm(b.arrival),
                 "checkout": hhmm(b.checkout), "comment": b.comment} for b in keep]

    def submit(self, kind, key, fn, *args):
        self.jobs.append((kind, key, self.pool.submit(fn, *args)))

    def read_notices(self):
        for key, text in self.new_notices:
            # Until it has been read properly, put nobody new into rooms it may be about.
            guess = clean_plan(rules.notice(text, self.layout()), self.layout())
            hold = sorted({r for c in guess["closures"] for r in c["rooms"]})
            if hold:
                self.rules.plans["reading"] = clean_plan({"summary": "being read", "closures": [
                    {"rooms": hold, "move_guests_out": False}]}, self.layout())
            self.submit("notice", key, self.brain.notice, *self.notice_args(key))
        self.new_notices = []

    def notice_args(self, key):
        text = str(self.state.events[key]["data"].get("text"))
        return text, hhmm(self.clock.now), self.guest_list(full=True), self.layout()

    def ask_about_comments(self):
        fresh = {}
        for b in self.state.bookings.values():
            if b.status in ("left", "cancelled") or self.comment_seen.get(b.id) == b.comment:
                continue
            self.comment_seen[b.id] = b.comment
            self.requests.pop(b.id, None)
            if b.comment:
                fresh[b.id] = b.comment
                # Keyword reading at once, replaced as soon as the AI answers.
                self.requests[b.id] = rules.comment(b.comment, self.layout(), b.room_type)
        if fresh:
            self.submit("comments", dict(fresh), self.brain.comments, fresh, self.guest_list(), self.layout(),
                        {bid: self.state.bookings[bid].room_type for bid in fresh})
        for m in self.messages.values():
            if m["state"] == "new":
                m["state"] = "thinking"
                b = self.state.bookings.get(m["booking"])
                context = {"hotel_time": hhmm(self.clock.now)}
                if b:
                    context.update(status=b.status, own_room=b.room, booked_type=b.room_type,
                                   planned_arrival=hhmm(b.arrival) if b.status == "expected" else None)
                self.submit("message", m, self.brain.message, m["text"], context, self.layout())

    def collect(self):
        """Take in the answers from the worker threads."""
        waiting = []
        for kind, key, job in self.jobs:
            if not job.done():
                waiting.append((kind, key, job))
                continue
            try:
                result = job.result()
            except Exception as e:
                self.note("error", f"{kind}: {type(e).__name__}: {e}")
                if kind == "message":
                    basic = rules.message(key["text"])
                    result = {**basic, "reply": template_reply(basic["topics"], basic["needs_repair"], key["text"]), "by": "rules",
                              "escalate": bool({"refund", "safety"} & set(basic["topics"]))}
                else:
                    self.rules.plans.pop("reading", None)
                    continue
            self.store.log("understood", what=kind, key=key if kind != "message" else key["id"], result=result)
            if kind == "comments":
                for bid, req in result.items():
                    if self.comment_seen.get(bid) == key[bid]:
                        self.requests[bid] = req
                        wish = {k: v for k, v in req.items() if v and k != "by"}
                        self.note("comment", f"{bid}: \"{key[bid]}\" -> {wish or 'no effect on room'} ({req.get('by')})")
            elif kind == "message":
                self.on_message(key, result)
            elif kind == "notice":
                self.rules.plans.pop("reading", None)
                if key in self.by_hand:
                    continue
                if result.get("by") == "ai" or not self.notice_tries.get(key):
                    self.apply_plan(f"notice {key}", result)
                if result.get("by") != "ai" and self.brain.llm and self.notice_tries.get(key, 0) < 4:
                    # Work with the keyword reading for now and keep asking the AI.
                    self.notice_tries[key] = self.notice_tries.get(key, 0) + 1
                    self.note("CHECK", "the AI did not answer: working with a keyword reading, trying the AI again")
                    self.submit("notice", key, self.brain.notice, *self.notice_args(key))
        self.jobs = waiting

    def on_message(self, m, got):
        m.update(state="ready", got=got)
        b = self.state.bookings.get(m["booking"])
        self.note("read", f"{m['booking']}: {got['topics']} repair={got['needs_repair']} ({got['by']})")
        if got["needs_repair"]:
            room = got.get("problem_room") or (b.room if b and b.status in ("staying", "left") else None)
            if room:
                due = m["at"] + (30 if "safety" in got["topics"] else 120)
                self.add_repair(room, due, f"message {m['id']}")
            else:
                self.note("warn", f"{m['booking']} reports something broken but has no room")
        if b and b.status in ("expected", "waiting"):
            hint = self.clock.parse(got.get("new_arrival_time"))
            if hint is not None:
                self.arrival_hint[b.id] = hint
            if got.get("room_request"):
                self.message_requests[b.id] = got["room_request"]

    def add_repair(self, room, due, why):
        room = str(room)
        for r in self.repairs:
            if r["room"] == room and (r["state"] == "todo" or r["why"] == why != "by hand"):
                r["due"] = min(r["due"], due)
                return
        self.repairs.append({"room": room, "due": due, "why": why, "state": "todo", "started": None})

    def apply_plan(self, source, plan):
        # Who has to leave a closed room is already clear from the closure. Extra rules for the
        # same guests would only narrow their choice to rooms that happened to be free just now.
        closed = {r for c in plan["closures"] if c["move_guests_out"] for r in c["rooms"]}
        def redundant(g):
            ids, rooms = g["who"].get("booking_ids"), g["who"].get("in_rooms")
            if not closed or set(g["who"]) - {"booking_ids", "in_rooms"} or not (ids or rooms):
                return False
            held = {self.state.bookings[i].room for i in ids or [] if i in self.state.bookings} | set(map(str, rooms or []))
            return held <= closed
        plan["guest_rules"] = [g for g in plan["guest_rules"] if not redundant(g)]
        self.rules.plans[source] = plan
        self.note("PLAN", f"{source} ({plan.get('by')}): {plan.get('summary')}")
        self.say(json.dumps({k: v for k, v in plan.items() if v not in (None, [], "")}, indent=2, ensure_ascii=False))
        if plan.get("human_note"):
            self.note("CHECK", str(plan["human_note"]))
        deadline = self.clock.parse(plan.get("deadline")) or (self.clock.now or 0) + 60
        for room in plan["repairs"]:
            self.add_repair(room, deadline - REPAIR_TIME, source)
        for room in plan["cleans"]:
            self.deadline_cleans[room] = deadline
        for ch in plan["arrival_changes"]:
            ids = [str(x) for x in ch.get("booking_ids") or []] or \
                  [b.id for b in self.state.bookings.values() if b.status == "expected"]
            for bid in ids:
                b = self.state.bookings.get(bid)
                t = self.clock.parse(ch.get("time"))
                if t is None and b and b.arrival is not None and isinstance(ch.get("shift_minutes"), (int, float)):
                    t = b.arrival + int(ch["shift_minutes"])
                if t is not None:
                    self.notice_arrival[bid] = t

    # ---------------------------------------------------------- bookkeeping
    def watch(self):
        now = self.clock.now
        for r in self.state.rooms.values():
            if r.clean or r.occupied_by:
                self.dirty_since.pop(r.room, None) if r.clean else None
            elif r.room not in self.dirty_since:
                self.dirty_since[r.room] = now
            if r.cleaner_inside or r.clean:
                self.clean_sent.pop(r.room, None)
        for r in self.repairs:
            if r["state"] == "active" and now >= r["started"] + REPAIR_TIME + 5:
                r["state"] = "done"         # the finished event got lost
        for b in self.state.bookings.values():
            if b.status == "waiting":
                since = self.waiting_since.setdefault(b.id, b.arrived_at or now)
                if now - since > PATIENCE + 5 and b.id not in self.gave_up:
                    self.gave_up.add(b.id)
                    self.note("LOST", f"{b.id} waited too long and left")

    def request_for(self, b):
        a, c = self.requests.get(b.id), self.message_requests.get(b.id)
        if not a or not c:
            return c or a
        out = dict(a)
        for k, v in c.items():       # the message is newer than the comment
            if v:
                out[k] = v
        return out

    def needs(self):
        now, out = self.clock.now, []
        for b in self.state.bookings.values():
            if b.id in self.gave_up:
                continue
            if b.status == "waiting":
                at = self.waiting_since.get(b.id, now)
                self.check_refusal(b)
                out.append(Need(b, at, at + PATIENCE, request=self.request_for(b), current=b.room,
                                refused=tuple(self.refused.get(b.id, ()))))
            elif b.status == "expected":
                # Guests who say they will be late sometimes are not: be ready for the earlier time.
                times = [t for t in (self.arrival_hint.get(b.id), b.arrival) if t is not None]
                at = self.notice_arrival.get(b.id, min(times) if times else None)
                if at is None:
                    at = 15 * 60
                if at >= 1440 and (b.arrival or at) >= 1440:
                    continue                      # not today
                at = max(at, now)
                out.append(Need(b, at, at + PATIENCE, request=self.request_for(b), current=b.room))
            elif b.status == "staying":
                deadline = self.rules.must_move(b, now)
                if deadline is not None:
                    out.append(Need(b, now, max(deadline, now + 5), True, self.request_for(b)))
        return out

    def check_refusal(self, b):
        """A waiting guest got a room but did not move in: do not offer the same room for ever."""
        room, given = self.state.rooms.get(b.room), self.assign_time.get(b.id)
        if not room or given is None or room.occupied_by or b.id in self.pinned:
            return
        if self.clock.now - max(given, self.waiting_since.get(b.id, given)) >= 4 and \
                room.room not in self.refused.get(b.id, ()):
            self.refused.setdefault(b.id, []).append(room.room)
            self.note("CHECK", f"{b.id} did not move into {room.room}, trying another room")

    # --------------------------------------------------------------- acting
    def act(self):
        now = self.clock.now
        self.send_replies(urgent=True)
        needs = self.needs()
        movers = {n.booking.room for n in needs if n.moving}
        broken = {r["room"] for r in self.repairs if r["state"] in ("todo", "active")}
        ready = self.planner.ready_times(now, movers, broken)
        reserved = self.pinned_rooms(needs, ready)
        plan = self.planner.solve(needs, ready, now)
        plan.rooms.update(reserved)
        self.last_plan = plan
        for bid in plan.unplaced:
            if bid not in self.warned:
                self.warned.add(bid)
                self.note("CHECK", f"no suitable room found yet for {bid}")
        # Most urgent first. It matters when the line is slow and every call takes seconds.
        self.give_rooms([n for n in needs if n.moving or n.booking.status == "waiting"], plan)
        self.send_repair()
        self.send_replies(urgent=False)
        self.send_cleaners(needs, plan)
        self.give_rooms([n for n in needs if not n.moving and n.booking.status == "expected"], plan)

    def pinned_rooms(self, needs, ready):
        out = {}
        for n in list(needs):
            room = self.pinned.get(n.booking.id)
            if room:
                out[n.booking.id] = room
                ready.pop(room, None)
                needs.remove(n)
        for room in out.values():
            ready.pop(room, None)
        return out

    def give_rooms(self, needs, plan):
        now = self.clock.now
        shutdown = [self.clock.parse(p.get("assign_before")) for p in self.rules.plans.values() if p.get("assign_before")]
        ahead = 24 * 60 if any(t and now <= t for t in shutdown) else GIVE_ROOM_AHEAD
        early = 0
        order = sorted(needs, key=lambda n: (n.booking.status != "waiting", not n.moving, n.at))
        for n in order:
            b, room = n.booking, plan.rooms.get(n.booking.id)
            if not room:
                continue
            target = self.state.rooms[room]
            if target.occupied_by or not target.clean or target.cleaner_inside:
                continue
            # Free and clean is not enough: a notice may keep the room closed for now.
            usable = self.rules.usable_from(room, now, now)
            if usable is None or usable > (n.at if b.status == "expected" else now):
                continue
            if b.status == "expected":
                if n.at - now > ahead or b.room == room or early >= 4:
                    continue
                early += 1
            if b.status == "waiting" and b.room == room and now - self.assign_time.get(b.id, -99) < 6:
                continue                          # just done, give /rooms a moment
            if n.moving:
                wish = (n.request or {}).get("allowed_rooms")
                if wish and room not in wish and n.latest - now > 40:
                    continue                      # a better room may come free in time
            self.assign(b, target, "moved because of notice" if n.moving else "")

    def assign(self, b, room, why=""):
        now = self.clock.now
        if now < self.assign_retry.get(b.id, 0):
            return False
        was = b.room
        try:
            answer = self.api.assign(b.raw_id, room.raw_id, tries=1 if b.status == "expected" else 3)
        except ApiError as e:
            self.assign_retry[b.id] = now + 3
            self.note("warn", f"assign {b.id} -> {room.room} failed: {e}")
            return False
        self.store.log("assign", booking=b.id, room=room.room, was=was, answer=answer)
        self.state.assigned[b.id] = room.room
        self.assign_time[b.id] = now
        if b.status in ("staying", "waiting"):
            old = self.state.rooms.get(was)
            if b.status == "staying" and old:
                old.occupied_by, old.clean = None, False
                self.dirty_since[old.room] = now
            room.occupied_by = b.id
        b.room = room.room
        self.note("room", f"{b.id} ({b.room_type}) -> {room.room} {why}".rstrip())
        return True

    def send_repair(self):
        now = self.clock.now
        if any(r["state"] == "active" for r in self.repairs) or not self.rules.repair_available(now):
            return
        todo = [r for r in self.repairs if r["state"] == "todo" and now >= r.get("retry", 0)
                and not self.rules.entry_blocked(r["room"], now, "no_repairs")]
        if not todo:
            return
        job = min(todo, key=lambda r: r["due"])
        room = self.state.rooms.get(job["room"])
        try:
            answer = self.api.repair(room.raw_id if room else job["room"])
        except ApiError as e:
            job["fails"] = job.get("fails", 0) + 1
            # After an unclear failure a refusal usually means the first call worked.
            if job.get("unclear") and e.status in (400, 409, 422):
                job.update(state="active", started=job["unclear"])
                return
            if e.unknown_outcome:
                job.setdefault("unclear", now)
            job["retry"] = now + (2 if job["fails"] < 5 else 10)
            self.note("warn", f"repair {job['room']} not started: {e}")
            return
        job.update(state="active", started=now)
        self.store.log("repair", room=job["room"], answer=answer)
        self.note("repair", f"{job['room']} (due {hhmm(job['due'])}, {job['why']})")

    def send_cleaners(self, needs, plan):
        now = self.clock.now
        inside = {r.room for r in self.state.rooms.values() if r.cleaner_inside}
        sent = {room for room, t in self.clean_sent.items() if now - t < 6}
        free = self.rules.cleaners(now) - len(inside | sent)
        if free <= 0:
            return
        wanted = {plan.rooms[n.booking.id]: (n.latest - PATIENCE if not n.moving else n.latest - 20)
                  for n in needs if n.booking.id in plan.rooms}
        todo = []
        for r in self.state.rooms.values():
            if r.occupied_by or r.clean or r.cleaner_inside or r.room in sent:
                continue
            if self.rules.entry_blocked(r.room, now, "no_cleaning"):
                continue
            due = self.dirty_since.get(r.room, now) + 240 - CLEAN_TIME
            # Rooms somebody is waiting for go first, then by deadline.
            due = min(due, wanted.get(r.room, 9999) - CLEAN_TIME, self.deadline_cleans.get(r.room, 9999) - CLEAN_TIME)
            todo.append((due, r))
        for due, r in sorted(todo, key=lambda p: (p[0], p[1].room))[:free]:
            try:
                answer = self.api.clean(r.raw_id)
            except ApiError as e:
                if e.unknown_outcome:
                    self.clean_sent[r.room] = now
                self.note("warn", f"clean {r.room}: {e}")
                break
            self.clean_sent[r.room] = now
            self.store.log("clean", room=r.room, answer=answer)
            self.note("clean", r.room)

    def send_replies(self, urgent):
        now = self.clock.now
        ready = [m for m in self.messages.values() if m["state"] == "ready" and now >= m.get("retry", 0)
                 and (not urgent or "safety" in m["got"]["topics"])]
        for m in sorted(ready, key=lambda m: m["at"])[:3]:
            got = m["got"]
            try:
                answer = self.api.reply(m["id"], got["reply"], got["topics"], got["escalate"])
            except ApiError as e:
                if e.status in (400, 404, 409, 422):
                    m["state"] = "done"     # already answered, or it never will be accepted
                m["retry"] = now + 2
                self.note("warn", f"reply {m['id']}: {e}")
                continue
            m["state"] = "done"
            self.store.log("reply", message=m["id"], got=got, answer=answer)
            self.note("reply", f"{m['booking']} {got['topics']}{' ESCALATED' if got['escalate'] else ''}: {got['reply'][:110]}")

    # ------------------------------------------------------- manual control
    def commands(self):
        for cmd in self.store.inbox():
            try:
                self.command(cmd)
            except Exception as e:
                self.note("warn", f"command {cmd}: {type(e).__name__}: {e}")

    def command(self, c):
        what = c.get("do")
        self.note("manual", json.dumps(c))
        if what == "assign":
            b, room = self.state.bookings[str(c["booking"])], self.state.rooms[str(c["room"])]
            if room.occupied_by and room.occupied_by not in (b.id, b.guest):
                self.note("warn", f"{room.room} is occupied by {room.occupied_by}; not done")
                return
            self.pinned[b.id] = room.room
            if room.clean and not room.cleaner_inside or c.get("force"):
                self.assign_retry.pop(b.id, None)
                self.assign(b, room, "by hand")
        elif what == "clean":
            self.deadline_cleans[str(c["room"])] = self.clock.now
        elif what == "repair":
            self.add_repair(c["room"], self.clock.now, "by hand")
        elif what == "plan":
            # A plan from a person replaces what was read from the notices so far.
            for key, ev in self.state.events.items():
                if ev.get("type") == "notice":
                    self.by_hand.add(key)
                    self.rules.plans.pop(f"notice {key}", None)
            self.rules.plans.pop("reading", None)
            self.apply_plan(c.get("name", "by hand"), {**clean_plan(c["plan"], self.layout()), "by": "hand"})
        elif what == "drop":
            self.by_hand |= {k for k, ev in self.state.events.items() if ev.get("type") == "notice"}
            if c.get("name") in (None, "all"):
                self.rules.plans.clear()
            else:
                self.rules.plans.pop(c["name"], None)
        elif what == "show":
            for b in sorted(self.state.bookings.values(), key=lambda b: (b.status, b.arrival or 0)):
                if b.status not in ("left", "cancelled"):
                    self.say(f"  {b.id} {b.guest} {b.room_type} {b.status} room={b.room} plan={self.last_plan.rooms.get(b.id) if self.last_plan else None} "
                             f"arr={hhmm(b.arrival)} out={hhmm(b.checkout)} kids={b.children} step_free={b.step_free} {b.comment!r}")
            for r in self.state.rooms.values():
                self.say(f"  {r.room} {r.type:7} {'clean' if r.clean else 'DIRTY'} {r.occupied_by or ''}")

    # -------------------------------------------------------------- output
    def note(self, kind, text):
        self.say(f"[{hhmm(self.clock.now)}] {kind:>10}  {text}")
        self.store.log("note", note=kind, text=text)

    def restore(self):
        """Carry on after a restart in the middle of a day."""
        old = self.store.load(self.clock.now)
        if not old:
            return
        self.state.assigned = old["assigned"]
        self.repairs = old["repairs"]
        self.rules.plans = old["plans"]
        self.deadline_cleans = old["deadline_cleans"]
        self.dirty_since = old["dirty_since"]
        self.pinned = old["pinned"]
        self.gave_up = set(old["gave_up"])
        for mid in old["answered"]:
            self.messages[mid] = {"id": mid, "booking": None, "at": 0, "text": "", "state": "done"}
        self.say("Restarted in the middle of the day: earlier work was loaded.")

    def snapshot(self):
        return {"now": self.clock.now, "assigned": self.state.assigned, "repairs": self.repairs,
                "plans": self.rules.plans, "deadline_cleans": self.deadline_cleans, "dirty_since": self.dirty_since,
                "pinned": self.pinned, "gave_up": sorted(self.gave_up),
                "answered": [k for k, m in self.messages.items() if m["state"] == "done"]}

    def summary(self):
        done = sum(m["state"] == "done" for m in self.messages.values())
        self.say(f"\nThe day has finished. Messages answered: {done}/{len(self.messages)}. "
                 f"Repairs sent: {sum(r['state'] != 'todo' for r in self.repairs)}/{len(self.repairs)}. "
                 f"Guests lost: {len(self.gave_up)}.\nFull log: {self.store.path}")
