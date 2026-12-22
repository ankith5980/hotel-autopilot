"""Chooses rooms for everybody at once.

Everyone who needs a room today (expected, waiting, or being moved out because of
a notice) is matched to rooms by minimum total cost (Hungarian algorithm), so an
early booking does not grab the one room that a later guest really needs.
"""
import itertools
from dataclasses import dataclass, field

from .state import RANK, rank

NEVER = 10 ** 9
NO_ROOM = 200_000        # leaving someone without a room
TOO_LATE = 60_000        # room ready only after the guest gives up
IGNORES_COMMENT = 12_000
CLEAN_TIME = 30
PATIENCE = 30


@dataclass
class Need:
    booking: object
    at: int                       # when the room is needed
    latest: int                   # when it is too late
    moving: bool = False
    request: dict = None          # what their comment or message asks for
    current: str = None           # room already given (kept unless there is a reason)
    refused: tuple = ()           # rooms the hotel system did not accept for them


@dataclass
class Plan:
    rooms: dict = field(default_factory=dict)     # booking_id -> room
    ready: dict = field(default_factory=dict)     # room -> minute it can be used
    unplaced: list = field(default_factory=list)


def hungarian(cost):
    """Minimum-cost assignment, rows <= columns. Returns the column of each row."""
    n, m = len(cost), len(cost[0])
    u, v, p, way = [0] * (n + 1), [0] * (m + 1), [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        low, used = [float("inf")] * (m + 1), [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], float("inf"), 0
            for j in range(1, m + 1):
                if not used[j]:
                    c = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if c < low[j]:
                        low[j], way[j] = c, j0
                    if low[j] < delta:
                        delta, j1 = low[j], j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    low[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            p[j0] = p[way[j0]]
            j0 = way[j0]
    out = [0] * n
    for j in range(1, m + 1):
        if p[j]:
            out[p[j] - 1] = j - 1
    return out


class Planner:
    def __init__(self, state, rulebook):
        self.state = state
        self.rules = rulebook

    # -- when can each room take a new guest? ---------------------------------
    def ready_times(self, now, leaving_rooms=(), broken=()):
        ready, queue = {}, 0
        cleaners = max(1, self.rules.cleaners(now))
        for r in self.state.rooms.values():
            if r.occupied_by:
                guest = self.state.occupant(r)
                if r.room in leaving_rooms:
                    t = now + CLEAN_TIME + 10
                elif guest and guest.checkout is not None and guest.checkout < 22 * 60:
                    # Overdue guests should be out any minute now.
                    t = max(now + 10, guest.checkout) + CLEAN_TIME + 5
                else:
                    continue
            elif r.cleaner_inside:
                t = now + 20
            elif not r.clean:
                t = now + CLEAN_TIME * (1 + queue // cleaners) + 3
                queue += 1
            else:
                t = now
            if r.room in broken:
                t = max(t, now + 50) if not r.occupied_by else t
            ready[r.room] = t
        return ready

    def cost(self, need, room, ready, now, floors=None):
        b = need.booking
        diff = room.rank - rank(b.room_type)
        if diff < 0 or (b.step_free and room.floor != 1) or room.room in need.refused:
            return NEVER
        t = self.rules.usable_from(room.room, ready, now)
        if t is None or not self.rules.guest_allowed(b, room.room, now):
            return NEVER
        want = max(need.at, now)
        total = 0
        if t > need.latest:
            total += TOO_LATE + 100 * min(t - need.latest, 300)
        if t > want:
            total += 40 * min(t - want, 120)
        elif t > now:
            total += 8 if want - t > 60 else 20     # prefer rooms that are ready already
        floor_wanted = False
        req = need.request
        if req:
            allowed = req.get("allowed_rooms")
            floor_wanted = bool(allowed)
            if allowed and room.room not in allowed:
                total += IGNORES_COMMENT
            if req.get("min_room_type") and room.rank < RANK[req["min_room_type"]]:
                total += IGNORES_COMMENT
            if req.get("preferred_rooms") and room.room not in req["preferred_rooms"]:
                total += 25
            total += self.near_cost(req.get("near"), room)
            if req.get("min_room_type"):
                diff = max(0, room.rank - max(rank(b.room_type), RANK[req["min_room_type"]]))
        if floors and b.id in floors and room.floor != floors[b.id]:
            total += IGNORES_COMMENT
        total += 60 * diff                           # keep big rooms for those who need them
        if room.floor == 1 and not b.step_free and not floor_wanted:
            total += 35                              # keep step-free rooms too
        if room.room == need.current:
            total -= 30                              # do not change plans for nothing
            if not need.moving and need.at - now < 20 and b.status == "expected":
                total -= 3000                        # they may walk in any minute: keep it
        return total

    def near_cost(self, near, room):
        if not near:
            return 0
        other = self.find(near["who"])
        target = None
        if other and other.status in ("staying", "waiting"):
            target = other.room
        elif str(near["who"]) in self.state.rooms:
            target = str(near["who"])
        if not target:
            return 0
        same = target[0] == room.room[0]
        if near.get("relation") == "different_floor":
            return IGNORES_COMMENT if same else 0
        gap = abs(int(target) - int(room.room))
        return (0 if same else IGNORES_COMMENT) + (15 * (gap - 1) if near.get("relation") == "next_to" and same else 0)

    def find(self, who):
        who = str(who).strip()
        if who in self.state.bookings:
            return self.state.bookings[who]
        low = who.lower()
        hits = [b for b in self.state.bookings.values()
                if b.guest and (low == b.guest.lower() or low in b.guest.lower()) and b.status != "cancelled"]
        return hits[0] if len(hits) == 1 else None

    def solve(self, needs, ready, now):
        plan = Plan(ready=ready)
        if not needs:
            return plan
        rooms = [self.state.rooms[r] for r in ready]
        # Pairs who want to be together and are both still to come: try each floor.
        by_id = {n.booking.id: n for n in needs}
        groups = []
        for n in needs:
            near = (n.request or {}).get("near")
            if near and near.get("relation") != "different_floor":
                other = self.find(near["who"])
                if other and other.id in by_id and other.id != n.booking.id:
                    group = next((g for g in groups if g & {n.booking.id, other.id}), None)
                    if group is None:
                        groups.append({n.booking.id, other.id})
                    else:
                        group |= {n.booking.id, other.id}
        best = None
        for combo in itertools.product((1, 2, 3, 4), repeat=min(len(groups), 3)):
            floors = {bid: f for g, f in zip(groups, combo) for bid in g}
            matrix = []
            for i, n in enumerate(needs):
                row = [self.cost(n, r, ready[r.room], now, floors) for r in rooms]
                # When the hotel is too full, house the earliest first: a later guest may
                # still get a room from a cancellation.
                no_room = NO_ROOM * 2 if n.moving else NO_ROOM + 20 * max(0, 1320 - n.at)
                matrix.append(row + [no_room if i == j else NEVER for j in range(len(needs))])
            picks = hungarian(matrix)
            total = sum(matrix[i][c] for i, c in enumerate(picks))
            if best is None or total < best[0]:
                best = (total, picks, matrix)
        _, picks, matrix = best
        for i, c in enumerate(picks):
            if c < len(rooms) and matrix[i][c] < NEVER:
                plan.rooms[needs[i].booking.id] = rooms[c].room
            else:
                plan.unplaced.append(needs[i].booking.id)
        return plan


class Rulebook:
    """Special rules that come from the notice or from the person at the keyboard."""

    def __init__(self, clock):
        self.clock = clock
        self.plans = {}         # source -> cleaned plan

    def _t(self, value, default=None):
        t = self.clock.parse(value)
        return default if t is None else t

    def closures(self):
        for p in self.plans.values():
            for c in p["closures"]:
                yield p, c, self._t(c["from"], 0), self._t(c["until"])

    def cleaners(self, now):
        n = 2
        for p in self.plans.values():
            if p.get("cleaners") is not None and self._t(p.get("cleaners_from"), 0) <= now < self._t(p.get("cleaners_until"), 9999):
                n = min(n, max(0, p["cleaners"]))
        return n

    def repair_available(self, now):
        return not any(p.get("repair_person") is False and self._t(p.get("repair_from"), 0) <= now < self._t(p.get("repair_until"), 9999)
                       for p in self.plans.values())

    def entry_blocked(self, room, now, what):
        """True when cleaners ("no_cleaning") or the repair person ("no_repairs") may not go in."""
        length = 30 if what == "no_cleaning" else 45
        return any(c[what] and room in c["rooms"] and now + length > start and (end is None or now < end)
                   for _, c, start, end in self.closures())

    def usable_from(self, room, ready, now):
        """A new guest stays overnight, so a closure later today rules the room out until it ends."""
        t = ready
        for _, c, _, end in self.closures():
            if room in c["rooms"]:
                if end is None:
                    return None
                t = max(t, end)
        return t

    @staticmethod
    def matches(who, b):
        if who.get("booking_ids") and b.id not in who["booking_ids"]:
            return False
        if who.get("step_free") is not None and b.step_free != who["step_free"]:
            return False
        if who.get("has_children") is not None and (b.children > 0) != who["has_children"]:
            return False
        if who.get("room_type") and rank(b.room_type) != rank(who["room_type"]):
            return False
        if who.get("in_rooms") and b.room not in [str(r) for r in who["in_rooms"]]:
            return False
        return True

    def guest_allowed(self, b, room, now):
        return all(room in g["allowed_rooms"] for p in self.plans.values() for g in p["guest_rules"]
                   if self.matches(g["who"], b))

    def must_move(self, b, now):
        """The deadline if a staying guest has to change rooms, else None."""
        found = []
        for p, c, start, end in self.closures():
            if not c["move_guests_out"] or b.room not in c["rooms"] or (end is not None and now >= end):
                continue
            deadline = self._t(p.get("deadline"), None)
            if deadline is None or (c["from"] and start > now):
                deadline = min(x for x in (deadline, start) if x is not None)
            # Someone who checks out in time does not need to be disturbed.
            if b.checkout is not None and b.checkout <= deadline - 5 and now < deadline - 20:
                continue
            found.append(max(deadline, now))
        for p in self.plans.values():
            for g in p["guest_rules"]:
                if g["move_if_staying"] and self.matches(g["who"], b) and b.room not in g["allowed_rooms"]:
                    deadline = self._t(p.get("deadline"), now)
                    if b.checkout is not None and b.checkout <= deadline - 5 and now < deadline - 20:
                        continue
                    found.append(max(deadline, now))
        return min(found) if found else None
