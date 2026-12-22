"""Hotel time as minutes since today's midnight (tomorrow 11:00 = 1440 + 660).

The API docs do not say how times are written, so this accepts "14:30", "2:30pm",
ISO timestamps, bare dates, "tomorrow 11:00" and "Day 2 11:00".
"""
import re
from datetime import date

OPEN, CLOSE = 6 * 60, 22 * 60
_HM = re.compile(r"(?<!\d)([01]?\d|2[0-4])[:.]([0-5]\d)(?::\d\d(?:\.\d+)?)?\s*([ap])?\.?(?:m\b)?", re.I)
_H = re.compile(r"(?<![\d:.])(\d{1,2})\s*([ap])\.?m\b", re.I)
_YMD = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DAY = re.compile(r"\bday\s*(\d+)", re.I)


def _hour(hour, half):
    hour = int(hour)
    if half and hour <= 12:
        hour = hour % 12 + (12 if half.lower() == "p" else 0)
    return hour


def split(value):
    """Return (day_number or None, minutes or None)."""
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return None, int(value)
    text = str(value)
    day = None
    m = _YMD.search(text)
    if m:
        try:
            day = date(*map(int, m.groups())).toordinal()
        except ValueError:
            pass
    else:
        m = _DAY.search(text)
        if m:
            day = int(m.group(1))
    hm = _HM.search(text)
    minutes = None
    if hm:
        minutes = _hour(hm.group(1), hm.group(3)) * 60 + int(hm.group(2))
    elif _H.search(text):
        minutes = _hour(*_H.search(text).groups()) * 60
    elif re.search(r"\bnoon\b|\bmidday\b", text, re.I):
        minutes = 720
    if day is None and "tomorrow" in text.lower():
        minutes = 1440 + (660 if minutes is None else minutes)
    return day, minutes


class Clock:
    def __init__(self):
        self.now = None      # minutes since today's midnight
        self.today = None    # day number, when hotel_time carries a date

    def update(self, hotel_time) -> None:
        day, minutes = split(hotel_time)
        if minutes is None:
            return
        if day is not None and self.today is None:
            self.today = day
        if day is not None:
            minutes += (day - self.today) * 1440
        self.now = minutes

    def reset(self):
        self.now = self.today = None

    def parse(self, value, date_only=660):
        day, minutes = split(value)
        if day is None and minutes is None:
            return None
        if minutes is None:
            minutes = date_only
        if day is not None and self.today is not None:
            minutes += (day - self.today) * 1440
        return minutes


def hhmm(minutes) -> str:
    if minutes is None:
        return "--:--"
    minutes = int(minutes)
    extra = f"+{minutes // 1440}d" if minutes >= 1440 else ""
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}{extra}"
