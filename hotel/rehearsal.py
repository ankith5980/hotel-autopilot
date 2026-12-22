"""python -m hotel notices: read made-up notices with the real AI and check the plans.
It does not touch the hotel system, so it can be run at any time."""
import json
import time

F = lambda *floors: [f"{f}0{n}" for f in floors for n in range(1, 6)]
LAYOUT = {r: {"floor": int(r[0]), "type": ["single", "single", "double", "double", "family"][int(r[2]) - 1]} for r in F(1, 2, 3, 4)}
BOOKINGS = [
    {"booking_id": "B1", "guest": "Ana Ruiz", "room_type": "single", "children": 0, "step_free": False, "status": "staying", "room": "302", "checkout": "11:00+1d"},
    {"booking_id": "B2", "guest": "Tom Berg", "room_type": "family", "children": 2, "step_free": False, "status": "staying", "room": "405", "checkout": "11:00+1d"},
    {"booking_id": "B3", "guest": "Lea Roy", "room_type": "double", "children": 0, "step_free": True, "status": "staying", "room": "103", "checkout": "11:00+1d"},
    {"booking_id": "B4", "guest": "Max Hall", "room_type": "double", "children": 0, "step_free": False, "status": "expected", "room": None, "arrival": "18:00"},
    {"booking_id": "B5", "guest": "Eva Lind", "room_type": "single", "children": 0, "step_free": False, "status": "expected", "room": None, "arrival": "19:30"}]


def closed(p, rooms, start=None, end=None, move=True):
    got = {r: c for c in p["closures"] for r in c["rooms"]}
    return sorted(got) == sorted(rooms) and all(
        (start is None or c["from"] == start) and (end == "any" or c["until"] == end) and c["move_guests_out"] == move for c in got.values())


def rule(p, key, rooms):
    return any(g["who"].get(key) and sorted(g["allowed_rooms"]) == sorted(rooms) for g in p["guest_rules"])


CASES = [
    ("The water on floor 3 will be turned off at 16:30 for the rest of the day. Guests on that floor must be in other rooms by then.",
     lambda p: closed(p, F(3), "16:30") and p["deadline"] == "16:30"),
    ("The lift has broken down and will not be repaired today. Guests with children must not stay above the second floor. Please sort this out by 16:00.",
     lambda p: rule(p, "has_children", F(1, 2)) and p["deadline"] == "16:00" and not p["closures"]),
    ("A pipe has burst. Rooms 203 to 205 cannot be used any more today. Everyone has to be out by 15:45.",
     lambda p: closed(p, ["203", "204", "205"]) and p["deadline"] == "15:45"),
    ("The power on the second floor will be off between 16:00 and 18:00. No guests may be in those rooms during that time.",
     lambda p: closed(p, F(2), "16:00", "18:00")),
    ("One of your two cleaners has gone home sick. You have one cleaner for the rest of the day.",
     lambda p: p["cleaners"] == 1 and not p["closures"]),
    ("The repair person has to leave at 15:30 and will be back at 18:00.",
     lambda p: p["repair_person"] is False and p["repair_from"] == "15:30" and p["repair_until"] == "18:00"),
    ("The room system will be switched off for maintenance at 16:00. Every guest still to arrive today must have a room before then.",
     lambda p: p["assign_before"] == "16:00" and not p["closures"]),
    ("Max Hall and Eva Lind are now travelling together and will both arrive at 15:30.",
     lambda p: {str(i) for a in p["arrival_changes"] for i in a.get("booking_ids") or []} == {"B4", "B5"}
     and all(a.get("time") == "15:30" for a in p["arrival_changes"])),
    ("The owner needs room 305 this evening. Keep it clean and free from 17:00.",
     lambda p: closed(p, ["305"], end="any") or closed(p, ["305"], end="any", move=False)),
    ("The heating on the top floor has failed. Families with children up there must be moved to a lower floor by 16:15.",
     lambda p: rule(p, "has_children", F(1, 2, 3)) and p["deadline"] == "16:15"),
]
MORE = [
    ("The fire alarm on floor 4 is faulty. Nobody may sleep there tonight. Move guests to other floors before 17:00.",
     lambda p: closed(p, F(4), end="any") and p["deadline"] == "17:00" and p["repair_person"] is None),
    ("The lift is stuck and the engineer cannot come before tomorrow. Guests who need step-free access must be on the ground floor by 16:30.",
     lambda p: rule(p, "step_free", F(1)) and not p["closures"]),
    ("Room 302 has bed bugs. Move the guest out by 15:30 and do not use the room again today.",
     lambda p: closed(p, ["302"]) and p["deadline"] == "15:30"),
    ("A wedding party is making noise on floor 2 tonight. Guests with children must not be on floor 2 after 18:00.",
     lambda p: rule(p, "has_children", F(1, 3, 4)) and not p["closures"]),
    ("Both cleaners must leave at 16:00 today. Every free room that is dirty has to be clean before then.",
     lambda p: p["cleaners"] == 0 and p["cleaners_from"] == "16:00"),
]


def rehearse(brain, cases=CASES):
    good = 0
    for i, (text, check) in enumerate(cases, 1):
        if brain.llm and i > 1:
            time.sleep(8)                # free plans allow only so many words per minute
        start = time.time()
        plan = brain.notice(text, "14:10", BOOKINGS, LAYOUT)
        try:
            ok = bool(check(plan))
        except Exception:
            ok = False
        good += ok
        print(f"{i:2} {'GOOD ' if ok else 'CHECK'} {time.time() - start:4.1f} s by {plan['by']}: {text}")
        if not ok:
            print("     " + json.dumps({k: v for k, v in plan.items() if v not in (None, [], "")}, ensure_ascii=False))
    print(f"\n{good} of {len(cases)} read as expected. CHECK means: look at the plan, it may still be fine.")
