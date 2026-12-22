"""Tiny JSON-only client for one or two AI services.

Models get overloaded at the worst moment, so this keeps a list of models from all the
services that are set up. It asks the best one, and when that one fails or takes more than a
few seconds it asks the next one as well. The first good answer wins. A model that failed is
asked last for a while."""
import json
import queue
import re
import threading
import time

from .net import Pool

DEFAULTS = {
    "anthropic": ("https://api.anthropic.com/v1", ["claude-haiku-5-5", "claude-sonnet-5-6"]),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai",
               ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.1-flash-lite"]),
    "groq": ("https://api.groq.com/openai/v1", ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]),
    "openai": ("https://api.openai.com/v1", []),
}
AT_ONCE = 4
POOL = Pool()
FAST = ("groq",)              # services that answer in about a second go first


class Model:
    def __init__(self, provider, key, url, name):
        self.provider, self.key, self.url, self.name = provider, key, url, name
        self.rest_until = 0.0
        self.plain = False        # refuses the optional settings
        self.gone = False         # wrong key or unknown model

    def ask(self, system, user, timeout, effort):
        if self.provider == "anthropic":
            path = "/messages"
            headers = {"x-api-key": self.key, "anthropic-version": "2023-06-01"}
            body = {"model": self.name, "max_tokens": 4000, "system": system,
                    "messages": [{"role": "user", "content": user}]}
        else:
            path = "/chat/completions"
            headers = {"Authorization": f"Bearer {self.key}"}
            body = {"model": self.name, "messages": [{"role": "system", "content": system},
                                                     {"role": "user", "content": user}]}
            if not self.plain:
                body["response_format"] = {"type": "json_object"}
                if self.provider in ("gemini", "groq"):
                    body["reasoning_effort"] = effort
        headers["Content-Type"] = "application/json"
        headers["User-Agent"] = "azzurro-hotel-agent/1.0"
        try:
            status, info, raw = POOL.post_json(self.url + path, body, headers, timeout)
            data = json.loads(raw) if 200 <= status < 300 else None
        except Exception as e:
            self.rest_until = time.monotonic() + 15
            raise RuntimeError(f"{self.name}: {type(e).__name__}: {e}") from None
        if data is None:
            text = raw[:300].decode("utf-8", "replace")
            if status == 400 and not self.plain and "key" not in text.lower():
                self.plain = True                     # once more without optional settings
                return self.ask(system, user, timeout, effort)
            pause = 30.0
            try:
                pause = min(60.0, max(3.0, float(info.get("retry-after") or 30)))
            except ValueError:
                pass
            self.rest_until = time.monotonic() + pause
            self.gone = status in (400, 401, 403, 404)
            raise RuntimeError(f"{self.name}: HTTP {status}: {text}")
        if self.provider == "anthropic":
            text = "".join(p.get("text", "") for p in data["content"] if p.get("type") == "text")
        else:
            text = data["choices"][0]["message"]["content"] or ""
        try:
            return parse_json(text)
        except ValueError as e:
            raise RuntimeError(f"{self.name}: unreadable answer: {e}") from None


class LLM:
    def __init__(self, provider, key, model="", base_url="", log=None):
        self.models = []
        self.log = log or (lambda *a, **k: None)
        self.last_model = None
        self.add(provider, key, model, base_url)

    def add(self, provider, key, model="", base_url=""):
        if provider not in DEFAULTS:
            raise ValueError(f"The AI provider must be one of {', '.join(DEFAULTS)}")
        url, usual = DEFAULTS[provider]
        # The setting may hold several names separated by commas; they are tried first.
        chosen = [m.strip() for m in model.split(",") if m.strip()]
        names = chosen + [m for m in usual if m not in chosen]
        if not names:
            raise ValueError(f"Set the model name for {provider}")
        new = [Model(provider, key, base_url or url, n) for n in names]
        # Take turns between services, so that one service being down costs little time.
        old, self.models = self.models, []
        if provider in FAST:
            old, new = new, old
        for i in range(max(len(old), len(new))):
            self.models += old[i:i + 1] + new[i:i + 1]

    def names(self):
        return ", ".join(m.name for m in self.models)

    def ask_json(self, system, user, budget=25, each=12, effort="low", patience=3.0):
        """Returns a parsed dict, or raises when no model answered within the budget."""
        begin = time.monotonic()
        end = begin + budget
        answers, running, error = queue.Queue(), 0, None
        asked = {}

        def work(model, timeout):
            try:
                answers.put((model, model.ask(system, user, timeout, effort), None))
            except Exception as e:
                answers.put((model, None, e))

        while True:
            now = time.monotonic()
            usable = [m for m in self.models if not m.gone]
            if not usable:
                raise error or RuntimeError("no usable AI model")
            line = sorted(usable, key=lambda m: m.rest_until > now)
            while line or running:
                left = end - time.monotonic()
                if left <= 0.2:
                    waiting = ", ".join(f"{n} for {time.monotonic() - t:.0f} s" for n, t in asked.items())
                    raise TimeoutError(f"no AI answer in time. Still waiting: {waiting or 'none'}. Last error: {error}")
                if line and running < AT_ONCE and left > 1.5:
                    model = line.pop(0)
                    asked[model.name] = time.monotonic()
                    threading.Thread(target=work, args=(model, min(each, left)), daemon=True).start()
                    running += 1
                try:
                    model, value, problem = answers.get(timeout=min(patience, left) if line and running < AT_ONCE else left)
                except queue.Empty:
                    continue                          # slow: ask one more
                running -= 1
                asked.pop(model.name, None)
                if problem is None:
                    self.last_model = model.name
                    return value
                error = problem
                self.log("ai_error", error=str(problem)[:400])
            time.sleep(0.6)


def parse_json(text):
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the answer")
    value, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value
