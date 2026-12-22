"""Commands:
  python -m hotel run                      run the hotel
  python -m hotel check                    test the key and the AI service
  python -m hotel notices                  read ten practice notices with the AI and check the plans
  python -m hotel notices2                 the three hardest of those and five different ones
While it runs, from a second terminal:
  python -m hotel show                     print bookings, plan and rooms in the first terminal
  python -m hotel assign BOOKING ROOM      give or move a guest, and keep it that way
  python -m hotel clean ROOM | repair ROOM
  python -m hotel close 301-305 [--from 15:00] [--until 18:00] [--by 15:00] [--stay]
  python -m hotel plan file.json           replace the notice plan (format: NOTICE_SYSTEM in brain.py)
  Get-Clipboard | python -m hotel plan -   the same, with the plan copied to the clipboard (Windows)
  python -m hotel drop                     forget all notice plans, including a wrong AI reading
"""
import argparse
import json
import sys
import time

from .config import Config


def send(cfg, **command):
    box = cfg.run_dir / "inbox"
    box.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}"
    tmp = box / f"{name}.tmp"
    tmp.write_text(json.dumps(command), encoding="utf-8")
    tmp.rename(box / f"{name}.json")
    print("Sent. Watch the first terminal.")


def make_llm(cfg, log=None):
    from .llm import LLM
    sets = [s for s in ((cfg.llm_provider, cfg.llm_key, cfg.llm_model, cfg.llm_base_url), cfg.llm2) if s[0] and s[1]]
    if not sets:
        return None
    llm = LLM(*sets[0], log=log)
    for s in sets[1:]:
        llm.add(*s)
    return llm


def main():
    for stream in (sys.stdout, sys.stderr):      # Windows consoles and accents
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    p = argparse.ArgumentParser(prog="hotel", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "check", "notices", "notices2", "show", "drop"):
        sub.add_parser(name)
    a = sub.add_parser("assign")
    a.add_argument("booking")
    a.add_argument("room")
    a.add_argument("--force", action="store_true")
    for name in ("clean", "repair"):
        sub.add_parser(name).add_argument("room")
    c = sub.add_parser("close")
    c.add_argument("rooms", nargs="+")
    c.add_argument("--from", dest="start")
    c.add_argument("--until")
    c.add_argument("--by")
    c.add_argument("--stay", action="store_true", help="staying guests do not have to move")
    sub.add_parser("plan").add_argument("file")
    args = p.parse_args()
    cfg = Config.load()

    if args.cmd in ("notices", "notices2"):
        from .brain import Brain
        from .rehearsal import CASES, MORE, rehearse
        errors = lambda kind, **k: print("     note:", " ".join(str(k.get("error")).split())[:120])
        llm = make_llm(cfg, errors)
        print(f"AI service: {llm.names() if llm else 'none, using keyword rules'}")
        return rehearse(Brain(llm, errors), CASES if args.cmd == "notices" else [CASES[1], CASES[5], CASES[9]] + MORE)
    if args.cmd in ("run", "check"):
        if not cfg.key:
            raise SystemExit("HOTEL_KEY is missing. Copy .env.example to .env and fill it in.")
        return run(cfg) if args.cmd == "run" else check(cfg)
    if args.cmd == "close":
        rooms = []
        for part in " ".join(args.rooms).replace(",", " ").split():
            lo, _, hi = part.partition("-")
            rooms += [str(n) for n in range(int(lo), int(hi or lo) + 1)]
        send(cfg, do="plan", name=f"close {' '.join(args.rooms)}", plan={
            "summary": "closed by hand", "deadline": args.by or args.start, "closures": [
                {"rooms": rooms, "from": args.start, "until": args.until, "move_guests_out": not args.stay}]})
    elif args.cmd == "plan":
        if args.file == "-":
            text = sys.stdin.read()
        else:
            with open(args.file, encoding="utf-8-sig") as f:
                text = f.read()
        text = text[text.find("{"):text.rfind("}") + 1]
        send(cfg, do="plan", name="by hand", plan=json.loads(text))
    elif args.cmd == "assign":
        send(cfg, do="assign", booking=args.booking, room=args.room, force=args.force)
    elif args.cmd in ("clean", "repair"):
        send(cfg, do=args.cmd, room=args.room)
    else:
        send(cfg, do=args.cmd)


def run(cfg):
    from .agent import Agent
    from .api import HotelApi
    from .brain import Brain
    from .store import Store
    store = Store(cfg.run_dir)
    llm = make_llm(cfg, store.log)
    print(f"AI service: {llm.names() if llm else 'none, using keyword rules'}")
    api = HotelApi(cfg.url, cfg.key, cfg.rps, log=store.log)
    try:
        Agent(api, Brain(llm, store.log), store).run()
    except KeyboardInterrupt:
        print("\nStopped by hand. Start it again to carry on.")


def check(cfg):
    from .api import ApiError, HotelApi
    from .brain import Brain
    api = HotelApi(cfg.url, cfg.key, cfg.rps)
    try:
        print("Hotel system: OK", api.request("GET", "/status", tries=2))
    except ApiError as e:
        if e.status in (401, 403):
            print("Hotel system: the key was refused:", e)
        elif e.status:
            print("Hotel system: reachable, no day running yet:", e)
        else:
            print("Hotel system: NOT reachable:", e)
    errors = []
    llm = make_llm(cfg, lambda kind, **k: errors.append(k.get("error")))
    if not llm:
        print("AI service: not set up. Keyword rules will be used.")
        return
    print("Connections (opening one, three times each):")
    from urllib.parse import urlsplit
    from .net import connect
    for url in dict.fromkeys([cfg.url] + [m.url for m in llm.models]):
        times = []
        for _ in range(3):
            began = time.time()
            try:
                connect(urlsplit(url), 5).close()
                times.append(f"{time.time() - began:.1f} s")
            except OSError as e:
                times.append(f"FAILED after {time.time() - began:.1f} s ({str(e)[:70]})")
        print(f"  {urlsplit(url).hostname}: {', '.join(times)}")
    print("AI models, one by one, with a real guest message:")
    from .brain import MESSAGE_SYSTEM

    def ping(m):
        began = time.time()
        try:
            got = m.ask(MESSAGE_SYSTEM, 'Context: {}\nGuest message: "The heating is broken, can someone come?"', 20, "low")
            return f"  OK    {time.time() - began:4.1f} s  {m.name}  {got.get('topics')}"
        except Exception as e:
            return f"  BUSY  {time.time() - began:4.1f} s  {' '.join(str(e).split())[:140]}"
    for m in llm.models:
        print(ping(m))
    brain = Brain(llm, lambda kind, **k: errors.append(k.get("error")))
    layout = {f"{f}0{n}": {"floor": f} for f in (1, 2, 3, 4) for n in (1, 2, 3, 4, 5)}
    start = time.time()
    got = brain.message("Hi, water is dripping from the ceiling right onto the lamp. I'd also like some of my money back.", {}, layout)
    print(f"AI service: {'OK' if got['by'] == 'ai' else 'FAILED, rules used'} in {time.time() - start:.1f} s{' with ' + llm.last_model if llm.last_model else ''}")
    print(json.dumps(got, indent=2, ensure_ascii=False))
    for e in errors:
        print("  note:" if got["by"] == "ai" else "  error:", " ".join(str(e).split())[:200])
    if got["by"] == "ai" and errors:
        print("  (A model was busy or refused, and a backup answered. That is fine.)")


if __name__ == "__main__":
    main()
