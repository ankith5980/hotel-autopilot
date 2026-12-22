"""Run log (JSON lines), restart file, and the inbox for manual commands."""
import json
import threading
import time
import traceback
from datetime import datetime


class Store:
    def __init__(self, run_dir):
        self.dir = run_dir
        self.box = run_dir / "inbox"
        self.box.mkdir(parents=True, exist_ok=True)
        for old in self.box.glob("*.json"):
            old.unlink()                         # commands for an earlier run
        self.path = run_dir / f"log-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
        self.saved = 0.0
        self.unsaved, self.lock = [], threading.Lock()

    def log(self, kind, **data):
        line = json.dumps({"wall": round(time.time(), 2), "kind": kind, **data}, ensure_ascii=False, default=str)
        # A sync tool such as OneDrive may lock the file for a moment: keep the lines and try later.
        with self.lock:
            self.unsaved.append(line)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write("\n".join(self.unsaved) + "\n")
                self.unsaved = []
            except OSError:
                pass

    def trace(self):
        self.log("traceback", text=traceback.format_exc())

    def inbox(self):
        out = []
        for path in sorted(self.box.glob("*.json")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
            try:
                path.unlink(missing_ok=True)
            except OSError:
                out.pop() if out else None       # still locked: read it again next time
        return out

    def save(self, agent):
        if time.monotonic() - self.saved < 3:
            return
        self.saved = time.monotonic()
        tmp = self.dir / "state.tmp"
        try:
            tmp.write_text(json.dumps({"wall": time.time(), **agent.snapshot()}, default=str), encoding="utf-8")
            tmp.replace(self.dir / "state.json")
        except OSError:
            pass                                 # Windows may briefly lock the file

    def load(self, now):
        try:
            old = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        # A later hotel time or an old file means it belongs to another day.
        if old["now"] is None or now is None or old["now"] > now or time.time() - old["wall"] > 600:
            return None
        return old
