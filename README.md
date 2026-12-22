# Hotel autopilot

A program that runs a 20-room hotel for a day through its API: it gives guests rooms, follows their
comments, sends cleaners and the repair person, answers messages, and reacts to an unexpected
operations notice before its deadline.

Python 3.9+ and nothing to install: it only uses the standard library.

## Run it

```
copy .env.example .env      (Windows)      cp .env.example .env      (Mac, Linux)
```

Put the hotel key in `.env`, and one or two AI keys if you have them (gemini, groq, anthropic, or any
OpenAI-compatible service). With two, a busy service is covered by the other. Then:

```
python -m hotel check       # tests the hotel key and the AI service
python -m hotel notices     # reads ten practice notices with the AI and checks the plans
python -m hotel notices2    # the hardest of those and five more
python -m hotel run         # waits for a day to start, then runs it
```

From a second terminal, while it runs:

```
python -m hotel show                                   # everything it knows
python -m hotel assign B123 204                        # give or move by hand, and keep it
python -m hotel close 301-305 --by 15:00 --until 18:00 # rooms closed, guests moved out
python -m hotel repair 204
python -m hotel clean 204
python -m hotel plan my_plan.json                      # full plan, format in NOTICE_SYSTEM (brain.py)
python -m hotel drop                                   # forget the notice plan if it was misread
```

Each run writes `run/log-*.jsonl` with every event, decision and error. The key is never logged.

## How it works

```
 hotel API ──> api.py ──> state.py ──> planner.py ──> agent.py ──> hotel API
             retries,    report +     best rooms     what to do
             rate limit  events       for everyone   this second
                            │              ▲
                            ▼              │
                         brain.py ── room wishes, topics, notice plan
                         AI, checked; keyword rules as fallback
```

- **AI reads, code decides.** The AI turns English into a small structured answer. Ordinary code validates
  it and makes every decision that has a rule: room size, step-free floors, deadlines, and when to escalate.
- **No promise about money.** Escalation is computed from the topics, and a reply that seems to promise
  money is replaced before it is sent.
- **Every page.** The booking report arrives in pages, which the documentation does not mention. The program finds
  out how to ask for the next page, and warns at the start if any occupied room has no matching booking.
- **Stale data.** The booking report can be an hour old. All booking events are applied on top of it in the
  order they happened, so an old report cannot undo a newer change.
- **Planning for everyone at once.** Expected, waiting and moving guests are matched to rooms by minimum
  total cost (Hungarian algorithm). It keeps big and step-free rooms for guests who need them.
- **An old system.** Requests stay under the limit and are retried with backoff. After an unclear answer to a
  POST, the program looks at the live state before trying again. Repeated events are ignored.
- **The notice** becomes a general plan: closed rooms with times, rules for groups of guests, fewer staff, repairs,
  changed arrivals. While it is being read, rooms it mentions are not given to new guests.
- **A person can step in** at any time with the commands above, and a restart in the middle of a day carries on.

## Tests

```
python -m unittest                                       # unit tests
python -m sim.play --seeds 1 2 3 --notice floor lift     # whole days, fast
python -m sim.server --minutes 6 --notice rooms          # a fake hotel to connect to
```

`sim/` is a fake hotel built from the public description. It injects errors, dropped connections and
repeated events. Its texts and scoring are approximations, not the real ones.

## Limits

- The keyword fallback only handles common wording. Use an AI service for real guests.
- Guests who are already staying are only moved because of a notice, never because they ask.
- It does not know the hotel's facts (breakfast times, parking), so it says the front desk will confirm.
