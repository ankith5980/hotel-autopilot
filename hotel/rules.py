"""Keyword understanding: the fallback when no AI service answers in time.

Every function returns the same shape the AI prompt asks for, so the rest of
the program does not care who did the reading.
"""
import re

TOPICS = ["room_problem", "noise", "late_arrival", "early_checkin", "refund",
          "lost_property", "safety", "question"]


def has(text, pattern):
    return re.search(pattern, text, re.I) is not None


def expand_rooms(text, layout):
    """Rooms named by number, by range (301-305), or by floor."""
    text = text.lower()
    found = set()
    for a, b in re.findall(r"\b([1-9]\d\d)\s*(?:-|–|to|through)\s*([1-9]\d\d)\b", text):
        found |= {r for r in layout if int(a) <= int(r) <= int(b)}
    found |= {r for r in re.findall(r"\b[1-9]\d\d\b", text) if r in layout}
    words = {"ground": 1, "first": 1, "second": 2, "third": 3, "fourth": 4, "top": 4,
             "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "one": 1, "two": 2, "three": 3, "four": 4}
    floors = {int(n) for n in re.findall(r"\bfloors?\s*([1-4])\b", text)}
    for a, b in re.findall(r"\bfloors?\s*([1-4])\s*(?:and|&|,|to|-)\s*([1-4])\b", text):
        floors |= {int(a), int(b)}
    floors |= {words[w] for w in re.findall(r"\b(ground|first|second|third|fourth|top|1st|2nd|3rd|4th)[ -]floor", text)}
    floors |= {words[w] for w in re.findall(r"\bfloors?\s*(one|two|three|four)\b", text)}
    return sorted(found | {r for r in layout if layout[r]["floor"] in floors})


def comment(text, layout, booked=None):
    """What a booking comment asks of the room."""
    t = " " + text.lower() + " "
    allowed, preferred, min_type = None, [], None
    on = lambda *fs: [r for r in layout if layout[r]["floor"] in fs]
    avoid = has(t, r"\b(not?|avoid|don'?t|never|anything but|except|hate|rather not|away from)\b")
    if has(t, r"wheelchair|crutch|walking (stick|frame)|step.?free|(can(no|')t|cannot|not able to|unable to|hard to|difficult\w*|struggle\w*|trouble|avoid|no|without)\b[^.]{0,25}\b(stairs?|steps|climb\w*)|\b(stairs?|steps|climb\w*)\b[^.]{0,25}(difficult|hard|trouble|problem|struggle|painful|impossible|not possible)|bad (knee|hip|leg|back)|broken (leg|ankle|foot)|(knee|hip|leg|ankle) (surgery|operation|injury)|mobility|scared of (lifts?|elevators?|heights)|afraid of (lifts?|elevators?|heights)|vertigo|(don'?t|not|never|can'?t) (like |use |take |using )*(the )?(lifts?|elevators?)"):
        allowed = on(1)
    elif has(t, r"(ground|first|1st|lowest|low|lower|bottom)[ -]floor|floor (1|one)\b|low(er)? down"):
        allowed = on(2, 3, 4) if avoid else on(1)
    elif has(t, r"(top|highest|4th|fourth)[ -]floor|floor (4|four)\b"):
        allowed = on(1, 2, 3) if avoid else on(4)
    elif has(t, r"(high|higher|upper)[ -]?floor|high(er)? up|as high as|high room"):
        allowed = on(1, 2) if avoid else on(3, 4)
        preferred = [] if avoid else on(4)
    else:
        named = expand_rooms(t, layout)
        if named:
            allowed = [r for r in layout if r not in named] if avoid else named
    if has(t, r"\bfamily room\b"):
        min_type = "family"
    elif has(t, r"\b(bigger|larger|more space|not enough (room|space)|too small|extra person|one more person|joining (me|us))\b"):
        min_type = "family" if "double" in str(booked).lower() or "family" in str(booked).lower() else "double"
    elif has(t, r"\b(double (bed|room)|two of us|my (wife|husband|partner|girlfriend|boyfriend) (is|will|and))\b"):
        min_type = "double"
    if has(t, r"\blast (year|time|summer|winter|month)|previous (stay|visit)") and not has(t, r"please|could|can (we|i|you)|would|this time|again"):
        allowed, preferred, min_type = None, [], None      # a memory, not a wish
    near = None
    m = re.search(r"(next to|near|close to|same floor as|beside|by) (booking |guest )?([A-Z]{1,4}-?\d{2,}|(?:Mr|Mrs|Ms|Dr)?\.? ?[A-Z][a-z]+(?: [A-Z][a-z]+)?)", text)
    if m:
        relation = "same_floor" if "floor" in m.group(1) else "next_to"
        near = {"who": m.group(3).strip(), "relation": relation}
    return {"allowed_rooms": allowed, "preferred_rooms": preferred, "min_room_type": min_type, "near": near}


BROKEN = (r"broken|not work|n'?t work|stopped working|leak|drip|flood|block|clog|won'?t (turn|open|close|lock|flush|start|heat|switch|stop|drain)|"
          r"does ?n'?t (turn|open|close|lock|flush|start|heat|switch|drain)|no (hot )?water|no (heating|power|electricity|light)|"
          r"no funciona|\broto|\brota\b|estropead|aver[ií]a|fuga|non funziona|guasto|perdita|ne (marche|fonctionne) p|en panne|fuite|cass[ée]|funktioniert nicht|kaputt|"
          r"out of order|faulty|smashed|cracked|stuck|jammed|fell off|come off|came off|came loose|loose|dead\b|only cold water|stone cold|overflow|flicker|keeps (tripping|going out)|snapped")
DANGER = (r"\bhumo|\bfuego|quemad|incendio|herid|fum[ée]e|\bfumo\b|\bfeu\b|bless[ée]|rauch|verletzt|"
          r"smoke|\bfire\b|burning|\bgas\b|spark|electric shock|got a shock|shock from|exposed wire|bare wire|injur|bleed|\bblood|hurt|"
          r"unconscious|faint|chest pain|ambulance|can'?t breathe|breathing|allergic reaction|broken glass|smashed|shattered|threat|"
          r"intruder|following me|dangerous|unsafe|slipped|carbon monoxide|socket|fell (down|over)|ceiling .*(fall|coming down|sag)|trapped|"
          r"(water|leak\w*|drip\w*|wet)[^.!?]{0,60}\b(on|onto|into|over|near|by|next to)\b (the |my |a |our )?(\w+ )?(lamp|lights?|electric\w*|plug|outlet|fuse|tv|cable|wires?)\b")


# Dangers so plain that they count even when the AI overlooks them.
CLEAR_DANGER = (r"smell(s|ing)? (of |like )?(gas|burning|smoke)|burning smell|\bsmoke (is |was )?(coming|in|from)|\bsparks?\b|sparking|electric shock|"
                r"(exposed|bare|loose|live) (electric\w* )?wir|on fire|carbon monoxide|"
                r"(water|leak\w*|drip\w*)[^.!?]{0,60}\b(on|onto|into|over)\b (the |my |a |our )?(\w+ )?(lamp|lights?|electric\w*|plugs?|sockets?|outlet|fuse|tv|cables?|wires?)\b")


def message(text):
    topics = []
    elsewhere = has(text, r"corridor|hallway|lobby|stairwell|outside (my|our|the) room|car park|restaurant") and not has(text, r"in (my|our|the) (room|bathroom)")
    broken = has(text, BROKEN)
    danger = has(text, DANGER) and not has(text, r"no one (is|was) hurt and")
    if broken or danger and not elsewhere and has(text, r"spark|wire|gas|socket|glass|burning|ceiling") or \
            not elsewhere and has(text, r"\b(dirty|stain|smells?|cockroach|bugs?|towels?|not (been )?clean|too (cold|hot)|freezing in)\b"):
        topics.append("room_problem")
    if has(text, r"nois|ruido|bruit|rumore|l[äa]rm|loud|music|shout|party|barking|can'?t sleep|banging|drilling|racket"):
        topics.append("noise")
    if has(text, r"(arriv|check.?in|get(ting)? there|be there|reach|land)[^.]{0,60}\b(late|later|delay|after (8|9|10|20|21)|midnight)|\blate arrival|delayed|running late|(late|later) (arriv|check.?in)|hold my room|keep my room"):
        topics.append("late_arrival")
    if has(text, r"early check.?in|check.?in (early|earlier|before)|(arriv|get(ting)? there|be there|land|come|drop)[^.]{0,50}\b(early|earlier)|room (be )?ready (early|earlier|before)|earlier than"):
        topics.append("early_checkin")
    if has(text, r"refund|money back|reembolso|devuel\w+|dinero|rimborso|rembours|erstatt|geld zur[üu]ck|compensat|reimburse|discount|charge(d)? (me )?(twice|back|wrong)|partial credit|pay (back|less)|not pay(ing)?|overcharged|return (my|the) (money|payment)|(some|part) of (my|the) (money|cost)"):
        topics.append("refund")
    if has(text, r"\blost\b|left (my|our|a|the|behind)|left [^.]{0,40}(behind|in the room|in my room)|forgot(ten)? (my|our|a|the)|can'?t find my|missing my|found (a|an|my)|anyone (found|handed|hand)|misplaced"):
        topics.append("lost_property")
    if danger:
        topics.append("safety")
    asks = "?" in text and has(text, r"\b(what|when|where|which|how|who|is there|are there|do you|does the|can (i|we|you)|could (i|we|you)|may i|is (the|it|breakfast|parking))\b")
    if not topics or (asks and has(text, r"breakfast|parking|wi-?fi|password|pool|gym|spa|checkout|check.?out|taxi|restaurant|luggage|bags|pets?|\bdog\b|airport|station|dinner|menu|laundry|iron")):
        topics.append("question")
    room = re.search(r"\broom (\d{3})\b", text, re.I)
    when = re.search(r"\b(\d{1,2})(?:[:.](\d\d))?\s*(am|pm)?\b", text, re.I)
    arrival = None
    if when and ("late_arrival" in topics or "early_checkin" in topics) and (when.group(2) or when.group(3)):
        hour = int(when.group(1)) + (12 if (when.group(3) or "").lower() == "pm" and int(when.group(1)) < 12 else 0)
        arrival = f"{hour:02d}:{when.group(2) or '00'}" if hour < 24 else None
    return {"topics": topics, "needs_repair": bool(broken or danger and not elsewhere and has(text, r"spark|wire|gas|socket|burning|ceiling")),
            "problem_room": room.group(1) if room else None, "new_arrival_time": arrival,
            "room_request": None, "reply": ""}


def _times(text):
    out = []
    for h, m, ap in re.findall(r"\b(\d{1,2})[:.](\d\d)\s*(am|pm)?", text, re.I):
        hour = int(h) + (12 if ap.lower() == "pm" and int(h) < 12 else 0)
        out.append(f"{hour:02d}:{m}")
    for h, ap in re.findall(r"(?<![:.\d])\b(\d{1,2})\s*(am|pm)\b", text, re.I):
        out.append(f"{int(h) % 12 + (12 if ap.lower() == 'pm' else 0):02d}:00")
    return out


def notice(text, layout):
    """Best effort for the common kinds of notice."""
    t = text.lower()
    rooms = expand_rooms(text, layout)
    times = _times(text)
    until = re.search(r"\b(?:until|till|back (?:on )?(?:at|by)|to|and)\s+(\d{1,2}[:.]\d\d)", t)
    by = re.search(r"\b(?:by|before|no later than)\s+(\d{1,2}[:.]\d\d)", t)
    start = re.search(r"\b(?:from|at|between|starting)\s+(\d{1,2}[:.]\d\d)", t)
    clean_time = lambda m: m.group(1).replace(".", ":").zfill(5) if m else None
    plan = {"summary": text[:200], "deadline": clean_time(by) or (times[0] if times else None),
            "closures": [], "guest_rules": [], "cleaners": None, "repairs": [], "cleans": [],
            "arrival_changes": [], "assign_before": None, "human_note": "read by keyword rules: please check"}
    if "lift" in t or "elevator" in t:
        up_to = lambda n: [r for r in layout if layout[r]["floor"] <= n]
        plan["guest_rules"].append({"who": {"step_free": True}, "allowed_rooms": up_to(1), "move_if_staying": True})
        if has(t, r"child|famil|kids"):
            m = re.search(r"(above|higher than|over) (?:the )?(?:floor )?(\d|first|second|third)|floors? (\d) (?:or|and) (\d)", t)
            words = {"first": 1, "second": 2, "third": 3}
            top = 1 if not m else int(m.group(4)) if m.group(4) else words.get(m.group(2)) or int(m.group(2))
            plan["guest_rules"].append({"who": {"has_children": True}, "allowed_rooms": up_to(top), "move_if_staying": True})
        return plan
    m = re.search(r"(one|1|only one|no)\b[^.]{0,20}\bcleaners?", t)
    if m and not rooms:
        sick = has(t, r"one (of (the|our|your) )?(two )?cleaners?[^.]{0,30}(ill|sick|home|off|unwell|away)")
        plan["cleaners"] = 0 if m.group(1) == "no" and not sick else 1
        return plan
    m = re.search(r"for (?:about |at least )?(one|an|two|three|four|\d+|half an) (hour|minute)", t)
    if m and not until and (start or plan["deadline"]):
        n = {"one": 1, "an": 1, "two": 2, "three": 3, "four": 4, "half an": 0.5}.get(m.group(1)) or int(m.group(1))
        begin = clean_time(start) or plan["deadline"]
        end = int(begin[:2]) * 60 + int(begin[3:]) + int(n * (60 if m.group(2) == "hour" else 1))
        until_text = f"{end // 60:02d}:{end % 60:02d}"
    else:
        until_text = clean_time(until)
    if rooms and has(t, r"\bclean\b") and has(t, r"empty|vacat"):
        plan["cleans"] = rooms
    if rooms:
        if has(t, r"\b(repair|fix)\b") and not has(t, r"move|empty|vacat|clos|out of use|leave"):
            plan["repairs"] = rooms
        elif has(t, r"\b(must|need\w*|should) (all )?be clean\b|clean(ed)? (before|by)") and not has(t, r"move|empty|vacat|clos"):
            plan["cleans"] = rooms
        else:
            plan["closures"].append({"rooms": rooms, "from": clean_time(start), "until": until_text,
                                     "move_guests_out": True, "no_cleaning": has(t, r"nobody|no one|no staff")})
    return plan
