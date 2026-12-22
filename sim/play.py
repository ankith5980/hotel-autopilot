"""Play whole days against the fake hotel and print the result.

    python -m sim.play --seeds 1 2 3 --notice floor --minutes 2
    python -m sim.play --perfect-reader     test planning alone, with texts read correctly
"""
import argparse
import tempfile
import threading
from pathlib import Path

from hotel import rules
from hotel.__main__ import make_llm
from hotel.agent import Agent
from hotel.api import HotelApi
from hotel.brain import Brain, clean_plan, clean_request
from hotel.config import Config
from hotel.store import Store

from .content import COMMENTS, MESSAGES, notices
from .server import Hotel, make_server


class PerfectReader(Brain):
    """Knows the answers, so mistakes that remain are planning mistakes."""

    def comments(self, items, guests, layout, booked=None):
        truth = dict(COMMENTS)
        return {k: {**clean_request({"allowed_rooms": truth.get(v)} if truth.get(v) != "bigger" else {"min_room_type": "double"}, layout), "by": "truth"} for k, v in items.items()}

    def message(self, text, context, layout):
        topics, repair = next((t, r) for x, t, r in MESSAGES if x == text)
        return {"topics": topics, "needs_repair": bool(repair), "problem_room": None, "new_arrival_time": None, "room_request": None,
                "reply": "Thank you, we are on it.", "escalate": bool({"refund", "safety"} & set(topics)), "by": "truth"}

    def notice(self, text, now, bookings, layout):
        times = rules._times(text) + ["17:00"]
        plan = next(p for t, p in notices(times[0], times[-2] if len(set(times[:-1])) > 1 else "x").values() if t == text)
        return clean_plan({**plan, "by": "truth"}, layout)


def play(seed, notice, minutes, faults, perfect, rps, verbose, paging="page", outage=0):
    hotel = Hotel(minutes, seed, notice, faults, paging, outage)
    server = make_server(hotel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store = Store(Path(tempfile.mkdtemp()))
    brain = PerfectReader() if perfect else Brain(make_llm(Config.load(), store.log), store.log)
    api = HotelApi(f"http://127.0.0.1:{server.server_port}/v1", "test", rps, log=store.log, timeout=6 * minutes / 12)
    say = print if verbose else (lambda *a: None)
    Agent(api, brain, store, say=say, tick=0.8 * minutes / 12).run()
    server.shutdown()
    return f"seed {seed} notice {notice} paging {paging}\n{hotel.result()}\n  log: {store.path}"


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--seeds", type=int, nargs="+", default=[1])
    p.add_argument("--notice", nargs="+", default=["floor"])
    p.add_argument("--minutes", type=float, default=3)
    p.add_argument("--faults", type=float, default=0.04)
    p.add_argument("--paging", nargs="+", default=["page"])
    p.add_argument("--outage", type=int, default=0, help="hotel minutes without a connection, from 12:40")
    p.add_argument("--perfect-reader", action="store_true")
    p.add_argument("-v", action="store_true")
    a = p.parse_args()
    rps = 4.4 * 12 / a.minutes            # same number of requests per hotel hour as a 12 minute day
    out = []
    threads = [threading.Thread(target=lambda s=s, n=n, g=g: out.append(play(s, n, a.minutes, a.faults, a.perfect_reader, rps, a.v, g, a.outage)))
               for s in a.seeds for n in a.notice for g in a.paging]
    [t.start() for t in threads]
    [t.join() for t in threads]
    print("\n".join(sorted(out)))
