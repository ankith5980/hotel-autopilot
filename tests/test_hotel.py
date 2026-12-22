import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from hotel import rules
from hotel.agent import Agent
from hotel.api import HotelApi
from hotel.brain import Brain, clean_plan, clean_request, language, safe_reply, without_inventions
from hotel.clock import Clock
from hotel.llm import LLM, parse_json
from hotel.planner import Planner, Need, Rulebook, hungarian
from hotel.state import State, _changes
from hotel.store import Store
from sim.content import COMMENTS, MESSAGES, notices

ROOMS = [{"room": f"{f}0{n}", "floor": f, "type": ["single", "single", "double", "double", "family"][n - 1],
          "occupied_by": None, "clean": True, "cleaner_inside": False} for f in range(1, 5) for n in range(1, 6)]
LAYOUT = {r["room"]: {"floor": r["floor"], "type": r["type"]} for r in ROOMS}


def make_state(now="12:00"):
    clock = Clock()
    clock.update(now)
    state = State(clock)
    state.set_rooms({"rooms": ROOMS})
    return clock, state


class ClockTest(unittest.TestCase):
    def test_formats(self):
        c = Clock()
        c.update("2026-03-01T06:00:00Z")
        self.assertEqual(c.now, 360)
        self.assertEqual(c.parse("14:30"), 870)
        self.assertEqual(c.parse("2026-03-02T11:00:00+05:30"), 1440 + 660)
        self.assertEqual(c.parse("2026-03-02"), 1440 + 660)
        self.assertEqual(c.parse("tomorrow 10:00"), 1440 + 600)
        self.assertIsNone(c.parse(None))
        for text, want in (("2:35pm", 875), ("13:10", 790), ("12:15am", 15), ("12:05 PM", 725), ("3pm", 900), ("around 11pm", 1380)):
            self.assertEqual(c.parse(text), want, text)


class PagingTest(unittest.TestCase):
    def test_every_way_of_paging(self):
        from sim.server import Hotel, make_server
        for kind in ("none", "page", "silent", "next", "cursor", "offset"):
            hotel = Hotel(60, 3, "floor", 0, kind)
            server = make_server(hotel)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            api = HotelApi(f"http://127.0.0.1:{server.server_port}/v1", "test", 500)
            for _ in range(2):
                bookings, pages = api.bookings()
                self.assertEqual(len(bookings), len(hotel.report), kind)
                self.assertGreater(len(bookings), 16)
            server.shutdown()
            server.server_close()


class StateTest(unittest.TestCase):
    def test_change_shapes(self):
        want = {"room_type": "double"}
        for data in ({"booking_id": 1, "room_type": "double"}, {"booking_id": 1, "changes": {"room_type": "double"}},
                     {"booking_id": 1, "field": "room_type", "old": "single", "new": "double"},
                     {"booking_id": 1, "changes": [{"field": "room_type", "from": "single", "to": "double"}]},
                     {"booking_id": 1, "changes": {"room_type": {"from": "single", "to": "double"}}},
                     {"booking_id": 1, "changed": ["room_type"], "new": {"room_type": "double"}}):
            self.assertEqual(_changes(data), want, data)

    def test_stale_report_does_not_undo_events(self):
        _, s = make_state()
        old = {"booking_id": "B1", "room_type": "single", "status": "expected", "arrival_time": "15:00"}
        s.set_report({"bookings": [old]})
        s.add_event({"event_id": 2, "type": "booking.changed", "occurred_at": "11:30", "data": {"booking_id": "B1", "room_type": "family"}})
        # delivered later but happened earlier
        s.add_event({"event_id": 3, "type": "booking.changed", "occurred_at": "11:00", "data": {"booking_id": "B1", "room_type": "double"}})
        s.set_report({"bookings": [old]})
        s.rebuild()
        self.assertEqual(s.bookings["B1"].room_type, "family")
        self.assertFalse(s.add_event({"event_id": 2, "type": "booking.changed"}))
        s.add_event({"event_id": 4, "type": "booking.cancelled", "occurred_at": "11:50", "data": {"booking_id": "B1"}})
        s.rebuild()
        self.assertEqual(s.bookings["B1"].status, "cancelled")


class PlannerTest(unittest.TestCase):
    def test_hungarian(self):
        self.assertEqual(hungarian([[4, 1, 3], [2, 0, 5], [3, 2, 2]]), [1, 0, 2])

    def test_scarce_rooms_are_kept(self):
        clock, s = make_state()
        for r in s.rooms.values():
            if r.room not in ("103", "303"):
                r.occupied_by = "X"
        s.set_report([{"booking_id": "A", "room_type": "single", "arrival_time": "13:00"},
                      {"booking_id": "B", "room_type": "double", "step_free": True, "arrival_time": "18:00"}])
        s.rebuild()
        planner = Planner(s, Rulebook(clock))
        needs = [Need(b, b.arrival, b.arrival + 30) for b in s.bookings.values()]
        plan = planner.solve(needs, planner.ready_times(clock.now), clock.now)
        self.assertEqual(plan.rooms, {"A": "303", "B": "103"})

    def test_same_floor_pair(self):
        clock, s = make_state()
        s.set_report([{"booking_id": "A", "guest": "Rossi", "room_type": "double", "arrival_time": "13:00"},
                      {"booking_id": "B", "guest": "Smith", "room_type": "family", "arrival_time": "14:00"}])
        s.rebuild()
        planner = Planner(s, Rulebook(clock))
        req = clean_request({"near": {"who": "Rossi", "relation": "same_floor"}}, LAYOUT)
        needs = [Need(s.bookings["A"], 780, 810), Need(s.bookings["B"], 840, 870, request=req)]
        plan = planner.solve(needs, planner.ready_times(clock.now), clock.now)
        self.assertEqual(plan.rooms["A"][0], plan.rooms["B"][0])

    def test_closure_windows(self):
        clock, _ = make_state("14:00")
        book = Rulebook(clock)
        book.plans["n"] = clean_plan({"deadline": "15:00", "closures": [{"rooms": ["301"], "from": "15:00", "until": "18:00"}]}, LAYOUT)
        self.assertEqual(book.usable_from("301", 840, 840), 1080)
        self.assertEqual(book.usable_from("302", 840, 840), 840)


class ReadingTest(unittest.TestCase):
    def test_comments(self):
        for text, allowed in COMMENTS:
            got = rules.comment(text, LAYOUT, "single")
            if allowed == "bigger":
                self.assertEqual(got["min_room_type"], "double", text)
            else:
                self.assertEqual(got["allowed_rooms"], allowed, text)

    def test_messages(self):
        for text, topics, repair in MESSAGES:
            got = rules.message(text)
            self.assertEqual(set(got["topics"]), set(topics), text)
            if repair is not None:
                self.assertEqual(got["needs_repair"], repair, text)

    def test_notices(self):
        for name, (text, want) in notices("15:00", "17:30").items():
            got = clean_plan(rules.notice(text, LAYOUT), LAYOUT)
            self.assertEqual([c["rooms"] for c in got["closures"]], [c["rooms"] for c in want.get("closures", [])], name)
            self.assertEqual(got["cleans"], want.get("cleans", []), name)
            self.assertEqual([c["until"] for c in got["closures"]], [c.get("until") for c in want.get("closures", [])], name)
            self.assertEqual(got["cleaners"], want.get("cleaners"), name)
            if "deadline" in want:
                self.assertEqual(got["deadline"], want["deadline"], name)

    def test_fallback_reply_language(self):
        text = "La ducha no funciona, sale muy poca agua. ¿Pueden venir a arreglarla?"
        got = Brain().message(text, {}, LAYOUT)
        self.assertIn("técnico", got["reply"])
        for text, _, _ in MESSAGES:
            if text.isascii():
                self.assertEqual(language(text), "en", text)
        self.assertEqual(language("Die Heizung ist kaputt und das Zimmer ist kalt."), "de")
        self.assertEqual(language("La douche ne marche pas dans ma chambre."), "fr")
        self.assertEqual(language("La doccia non funziona, per favore venite in camera."), "it")

    def test_no_invented_facts(self):
        reply = "I am sorry about the hot water. Our repair person is coming. Breakfast finishes at 10:00 AM every day."
        got = without_inventions(reply, "No hot water. Also what time does breakfast finish?")
        self.assertNotIn("10:00", got)
        self.assertIn("repair person", got)
        self.assertIn("front desk will confirm", got)
        reply = "We noted your arrival around 23:00. Our desk is staffed around the clock."
        got = without_inventions(reply, "I'll only get to you around 11pm. Will someone be there?")
        self.assertIn("23:00", got)
        self.assertNotIn("clock", got)

    def test_no_money_promises(self):
        for bad in ("Sorry! We will refund you tonight's stay.", "I can offer you a discount of 20% for the trouble.",
                    "Your refund has been approved, sorry again."):
            self.assertNotEqual(safe_reply(bad, ["refund"]), bad)
        good = "I'm sorry about this. I have asked our manager to look at your request and contact you."
        self.assertEqual(safe_reply(good, ["refund"]), good)


class AITest(unittest.TestCase):
    """The AI path, against a local stand-in for an OpenAI-compatible service."""

    def serve(self, answer):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                raw = json.dumps({"choices": [{"message": {"content": answer}}]}).encode()
                self.send_response(200 if answer else 500)
                self.end_headers()
                self.wfile.write(raw)
        server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return Brain(LLM("openai", "k", "m", f"http://127.0.0.1:{server.server_port}"))

    def test_code_decides_escalation_and_guards_reply(self):
        brain = self.serve('```json\n{"topics": ["refund", "nonsense"], "needs_repair": false, "escalate": false, "reply": "Sure, we will give you a full refund."}\n```')
        got = brain.message("Money back please", {}, LAYOUT)
        self.assertEqual((got["by"], got["topics"], got["escalate"]), ("ai", ["refund"], True))
        self.assertNotIn("full refund", got["reply"])

    def test_overlooked_danger(self):
        brain = self.serve('{"topics": ["room_problem", "refund"], "needs_repair": true, "reply": "Our repair team is on the way to you."}')
        got = brain.message("Water is dripping from the ceiling right onto the lamp. I'd like some money back.", {}, LAYOUT)
        self.assertEqual((set(got["topics"]), got["escalate"]), ({"safety", "room_problem", "refund"}, True))
        self.assertIn("safety", got["reply"])
        got = brain.message("The tap is dripping and the lamp is broken. I'd like some money back.", {}, LAYOUT)
        self.assertNotIn("safety", got["topics"])

    def test_notice_mistakes_are_corrected(self):
        """Real answers of an AI model that would have done harm."""
        from hotel.rehearsal import BOOKINGS, CASES
        lift = {"deadline": "16:00", "cleaners": 2, "repair_person": False, "guest_rules": [
            {"who": {"booking_ids": ["B2"], "children": True, "room_type": "family"}, "allowed_rooms": ["105", "205"], "move_if_staying": True},
            {"who": {"booking_ids": ["B3"], "step_free": True, "room_type": "double"}, "allowed_rooms": ["103", "104"], "move_if_staying": False},
            {"who": {"booking_ids": ["B4"], "room_type": "double"}, "allowed_rooms": ["104", "203"], "move_if_staying": False}]}
        away = {"cleaners": 2, "repair_from": "15:30", "repair_until": "18:00"}
        heat = {"deadline": "16:15", "cleaners": 2, "guest_rules": [{"who": {"booking_ids": ["B2"], "room_type": "family", "has_children": True,
                "in_rooms": ["405"]}, "allowed_rooms": ["105", "205", "305"], "move_if_staying": True}]}
        for number, answer in ((2, lift), (6, away), (10, heat)):
            text, check = CASES[number - 1]
            got = self.serve(json.dumps(answer)).notice(text, "14:10", BOOKINGS, LAYOUT)
            self.assertEqual(got["by"], "ai")
            self.assertTrue(check(got), got)
            if number == 2:
                self.assertIsNone(got["repair_person"])
                self.assertEqual(len(got["guest_rules"]), 2)

    def test_falls_back(self):
        got = self.serve("").message("What time is breakfast?", {}, LAYOUT)
        self.assertEqual((got["by"], got["topics"], got["escalate"]), ("rules", ["question"], False))

    def test_busy_model_is_replaced(self):
        asked = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                asked.append(body["model"])
                code = 503 if body["model"] == "busy" else 404 if body["model"] == "old" else 400 if "response_format" in body else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [{"message": {"content": '{"topics": ["noise"], "reply": "We will ask them to be quiet, sorry."}'}}]}).encode())
        server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        brain = Brain(LLM("openai", "k", "busy,old,fussy", f"http://127.0.0.1:{server.server_port}"))
        got = brain.message("It is so loud", {}, LAYOUT)
        self.assertEqual((got["by"], got["topics"]), ("ai", ["noise"]))
        self.assertEqual(asked[:3], ["busy", "old", "fussy"])
        asked.clear()
        brain.message("It is so loud", {}, LAYOUT)
        self.assertEqual(asked, ["fussy"])      # resting models are not asked first

    def test_slow_model_is_overtaken_and_second_service_is_used(self):
        import time

        def serve(delay, code):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_POST(self):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    time.sleep(delay)
                    try:
                        self.send_response(code)
                        self.end_headers()
                        self.wfile.write(b'{"choices": [{"message": {"content": "{\\"n\\": 1}"}}]}')
                    except OSError:
                        pass
            server = HTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return f"http://127.0.0.1:{server.server_port}"
        for delay, code in ((6, 200), (0, 503), (0, 401)):
            llm = LLM("openai", "k", "first", serve(delay, code))
            llm.add("openai", "k", "second", serve(0, 200))
            start = time.time()
            self.assertEqual(llm.ask_json("s", "u", budget=5, patience=0.3), {"n": 1})
            self.assertEqual(llm.last_model, "second")
            self.assertLess(time.time() - start, 2)

    def test_water_near_electrics_is_danger(self):
        got = rules.message("Water is dripping from the ceiling right onto the lamp.")
        self.assertEqual(set(got["topics"]), {"room_problem", "safety"})
        self.assertNotIn("safety", rules.message("The tap is leaking and the lamp is broken.")["topics"])

    def test_parse(self):
        self.assertEqual(parse_json('Here: {"a": {"b": 1}} ok'), {"a": {"b": 1}})


class ManualTest(unittest.TestCase):
    def test_close_and_assign_by_hand(self):
        class Api:
            calls = []

            def assign(self, b, r, tries=1):
                self.calls.append((b, r))
                return {}
        api = Api()
        agent = Agent(api, Brain(), Store(Path(tempfile.mkdtemp())), say=lambda *a: None)
        agent.clock.update("12:00")
        agent.state.set_rooms({"rooms": [{**r, "occupied_by": "B1"} if r["room"] == "301" else r for r in ROOMS]})
        agent.state.set_report([{"booking_id": "B1", "room_type": "single", "status": "staying", "checkout_due": "tomorrow 11:00"}])
        agent.state.rebuild()
        agent.command({"do": "plan", "name": "x", "plan": {"deadline": "14:00", "closures": [{"rooms": ["301", "302", "303"]}]}})
        needs = agent.needs()
        self.assertEqual([n.booking.id for n in needs], ["B1"])
        agent.command({"do": "assign", "booking": "B1", "room": "402"})
        self.assertEqual(api.calls, [("B1", "402")])


if __name__ == "__main__":
    unittest.main()
