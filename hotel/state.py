"""What we believe about the hotel.

The booking report is up to an hour old, so it is only a base layer. Every
booking event we have ever seen is re-applied on top of it, in the order things
happened, so a stale report can never undo a newer change.
"""
from dataclasses import dataclass, field

RANK = {"single": 0, "double": 1, "family": 2}
BOOKING_EVENTS = {"booking.created", "booking.changed", "booking.cancelled",
                  "guest.arrived", "guest.checked_out"}


def rank(room_type) -> int:
    text = str(room_type or "").lower()
    for name, value in RANK.items():
        if name in text:
            return value
    if "twin" in text:
        return 1
    return 0


def as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "y")
    return bool(value)


def as_count(value) -> int:
    if isinstance(value, (list, tuple)):
        return len(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1 if as_bool(value) else 0


def room_key(value):
    if isinstance(value, dict):
        value = value.get("room") or value.get("number")
    return None if value in (None, "", 0) else str(value)


@dataclass
class Room:
    room: str
    raw_id: object
    floor: int
    type: str
    occupied_by: str = None
    clean: bool = True
    cleaner_inside: bool = False

    @property
    def rank(self):
        return rank(self.type)

    @classmethod
    def parse(cls, d):
        key = str(d["room"])
        occ = d.get("occupied_by")
        if isinstance(occ, dict):
            occ = occ.get("booking_id") or occ.get("guest")
        return cls(key, d["room"], int(d.get("floor") or key[0]), d.get("type") or "single",
                   str(occ) if occ else None, as_bool(d.get("clean", True)),
                   as_bool(d.get("cleaner_inside")))


@dataclass
class Booking:
    id: str
    raw_id: object = None
    guest: str = ""
    room_type: str = "single"
    children: int = 0
    step_free: bool = False
    nights: int = 1
    comment: str = ""
    arrival: int = None
    checkout: int = None
    status: str = "expected"      # expected, waiting, staying, left, cancelled
    room: str = None              # room it holds or sits in
    arrived_at: int = None
    known: bool = True            # False: only an event has mentioned it, details are missing
    raw: dict = field(default_factory=dict)


def _status_word(value) -> str:
    s = str(value or "").lower().replace("-", "_").replace(" ", "_")
    if "cancel" in s:
        return "cancelled"
    if "no_show" in s or "checked_out" in s or "left" in s or "depart" in s or "gone" in s:
        return "left"
    if "stay" in s or "in_house" in s or "checked_in" in s or "inhouse" in s or "occup" in s:
        return "staying"
    if "arrived" in s or "wait" in s:
        return "waiting"
    return "expected"


def _changes(data: dict) -> dict:
    """booking.changed may be flat, nested, or a field/old/new triple."""
    out = {}
    for name in ("changes", "changed", "change", "booking", "new", "fields", "updates"):
        part = data.get(name)
        if isinstance(part, dict):
            out.update(_changes(part) if "field" in part else part)
        elif isinstance(part, list):
            for item in part:
                if isinstance(item, dict):
                    out.update(_changes(item))
    if isinstance(data.get("field"), str):
        for name in ("new", "to", "value", "new_value"):
            if name in data:
                out[data["field"]] = data[name]
                break
    skip = {"booking_id", "changes", "changed", "change", "booking", "new", "old", "fields",
            "updates", "field", "to", "from", "value", "new_value", "old_value", "before", "after"}
    out.update({k: v for k, v in data.items() if k not in skip})
    fixed = {}
    for k, v in out.items():
        if isinstance(v, dict):    # {"room_type": {"from": "single", "to": "double"}}
            for name in ("to", "new", "after", "value"):
                if name in v:
                    v = v[name]
                    break
        fixed[k] = v
    return fixed


class State:
    def __init__(self, clock):
        self.clock = clock
        self.rooms: dict[str, Room] = {}
        self.report: dict[str, dict] = {}
        self.events: dict = {}            # event_id -> event
        self.assigned: dict[str, str] = {}   # our own successful assignments
        self.bookings: dict[str, Booking] = {}

    # -- input --------------------------------------------------------------
    def set_rooms(self, answer):
        items = answer.get("rooms", answer) if isinstance(answer, dict) else answer
        if isinstance(items, list) and items:
            self.rooms = {r.room: r for r in map(Room.parse, items)}

    def set_report(self, answer):
        items = answer.get("bookings", answer) if isinstance(answer, dict) else answer
        if isinstance(items, list):
            # Added to what we have: a page that failed must not make guests disappear.
            self.report.update({str(b["booking_id"]): b for b in items if b.get("booking_id") is not None})

    def add_event(self, event) -> bool:
        """True when the event is new. The feed may repeat events."""
        key = str(event.get("event_id"))
        if key in self.events:
            return False
        self.events[key] = event
        return True

    # -- derive -------------------------------------------------------------
    def rebuild(self):
        parse = self.clock.parse
        raw = {k: dict(v) for k, v in self.report.items()}
        flags = {k: {} for k in raw}
        ordered = sorted(enumerate(self.events.values()),
                         key=lambda p: (parse(p[1].get("occurred_at")) or 0, p[0]))
        for _, ev in ordered:
            kind, data = ev.get("type"), ev.get("data") or {}
            if kind not in BOOKING_EVENTS:
                continue
            nested = data.get("booking") if isinstance(data.get("booking"), dict) else {}
            bid = data.get("booking_id") or nested.get("booking_id")
            if bid is None:
                continue
            bid = str(bid)
            b = raw.setdefault(bid, {"booking_id": data.get("booking_id", nested.get("booking_id"))})
            f = flags.setdefault(bid, {})
            if kind == "booking.created":
                for k, v in {**{k: v for k, v in data.items() if k != "booking"}, **nested}.items():
                    b[k] = v
            elif kind == "booking.changed":
                b.update(_changes(data))
            elif kind == "booking.cancelled":
                f["cancelled"] = True
            elif kind == "guest.arrived":
                f["arrived_at"] = parse(ev.get("occurred_at"))
                f["arrived"] = True
            elif kind == "guest.checked_out":
                f["left"] = True

        occupied = {r.occupied_by: r.room for r in self.rooms.values() if r.occupied_by}
        out = {}
        for bid, b in raw.items():
            f = flags.get(bid, {})
            guest = str(b.get("guest") or "")
            status = _status_word(b.get("status"))
            room = self.assigned.get(bid) or room_key(b.get("room"))
            if f.get("left"):
                status = "left"
            elif f.get("cancelled") or status == "cancelled":
                status = "cancelled"
            elif bid in occupied or (guest and guest in occupied):
                status, room = "staying", occupied.get(bid) or occupied.get(guest)
            elif f.get("arrived") and status != "left":
                status = "waiting"
            elif status == "staying" and self.rooms:
                # /rooms is live and does not show them, so the report is old.
                status = "left"
            out[bid] = Booking(
                id=bid, raw_id=b.get("booking_id", bid), guest=guest,
                # Without details, assume they need the biggest room: that suits anyone.
                room_type=b.get("room_type") or "family", known=bool(b.get("room_type")), children=as_count(b.get("children")),
                step_free=as_bool(b.get("step_free")), nights=as_count(b.get("nights")) or 1,
                comment=str(b.get("comment") or "").strip(),
                arrival=parse(b.get("arrival_time"), date_only=15 * 60),
                checkout=parse(b.get("checkout_due")), status=status, room=room,
                arrived_at=f.get("arrived_at"), raw=b)
        self.bookings = out

    def strangers(self):
        """Guests in rooms that no booking explains: a sign that the report is incomplete."""
        return [r.room for r in self.rooms.values() if r.occupied_by and self.occupant(r) is None]

    def room_of(self, booking_id):
        b = self.bookings.get(str(booking_id))
        return b.room if b else None

    def occupant(self, room: Room):
        """The booking staying in a room (occupied_by may be an id or a name)."""
        if not room.occupied_by:
            return None
        b = self.bookings.get(room.occupied_by)
        if b:
            return b
        for b in self.bookings.values():
            if b.guest and b.guest == room.occupied_by and b.status == "staying":
                return b
        return None
