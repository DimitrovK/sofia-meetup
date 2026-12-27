"""Is a venue open at a given time? A strict reader for the common subset of OSM ``opening_hours``.

Understood:
  * ``24/7`` (as the whole value or as a rule's time);
  * rules separated by ``;`` -- a later rule replaces earlier ones for the days it names; a rule
    after ``, `` following a time (``Mo-Fr 08:00-20:00, Sa 09:00-14:00``) adds to them instead;
  * day selectors ``Mo``..``Su`` with ranges and commas (``Mo-Fr``, ``Mo,We,Fr``, ``Fr-Mo`` wraps);
    a rule without a day selector applies to every day;
  * ``PH`` (public holiday): ignored next to weekdays (``Su,PH``). A rule for ``PH`` alone cannot be
    placed on a weekday, so on a Bulgarian public holiday any value that mentions ``PH`` is unknown;
  * times ``HH:MM-HH:MM`` (comma lists), ending past midnight (``18:00-02:00``, ``24:00``, ``26:00``):
    the part after midnight belongs to the previous day's rule, even if a later rule closes the next day;
  * ``off`` / ``closed``.

Anything else (months, weeks, ``sunrise``, quoted comments, ``||``, open ends ``+``, a day selector
without a time, ...) makes the whole value unknown: ``is_open`` returns None rather than guessing.
``open_until`` says when the current open period ends (for "closes at 20:15").
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from functools import lru_cache

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
_DAY = {d.lower(): i for i, d in enumerate(DAYS)}
_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")
_RULE = re.compile(r"(?:(?P<days>[A-Za-z]{2}(?:\s*[-,]\s*[A-Za-z]{2})*)\s+)?(?P<sel>.+)")
_ADDITIONAL = re.compile(r"(?<=\d),\s*(?=[A-Za-z]{2}\b)")  # "...20:00, Sa 09:00-14:00"


class _Unparsable(ValueError):
    pass


def _days(sel: str) -> tuple[set[int], bool]:
    """'Mo-Fr,Su,PH' -> ({0..4, 6}, mentions PH)."""
    out: set[int] = set()
    ph = False
    for item in (s.strip() for s in sel.split(",")):
        if item.upper() == "PH":
            ph = True
            continue
        parts = [p.strip().lower() for p in item.split("-")]
        if not all(p in _DAY for p in parts) or len(parts) > 2:
            raise _Unparsable(item)
        a = _DAY[parts[0]]
        b = _DAY[parts[-1]]
        i = a
        while True:  # Fr-Mo wraps over the week's end
            out.add(i)
            if i == b:
                break
            i = (i + 1) % 7
    return out, ph


def _times(sel: str) -> list[tuple[int, int]]:
    """'10:00-14:00,18:00-02:00' -> [(600, 840), (1080, 1560)] minutes from the day's start."""
    s = sel.strip().lower()
    if s in ("off", "closed"):
        return []
    if s == "24/7":
        return [(0, 1440)]
    out = []
    for part in (p.strip() for p in s.split(",")):
        m = _TIME.fullmatch(part)
        if not m:
            raise _Unparsable(part)
        h1, m1, h2, m2 = (int(g) for g in m.groups())
        if m1 > 59 or m2 > 59 or h1 > 23:
            raise _Unparsable(part)
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if end == start or end > 48 * 60:
            raise _Unparsable(part)
        if end < start:  # "18:00-02:00", "11:00-00:00": into the next morning
            end += 24 * 60
        out.append((start, end))
    return out


@lru_cache(maxsize=4096)
def _schedule(spec: str) -> tuple[tuple[tuple[tuple[int, int], ...], ...], bool] | None:
    """Per weekday (Mo=0) its intervals in minutes (end may pass 1440), and whether ``PH`` is mentioned.
    None if the value is outside the understood subset."""
    s = spec.strip()
    if not s or '"' in s or "||" in s:
        return None
    week: list[list[tuple[int, int]]] = [[] for _ in range(7)]
    ph_any = False
    try:
        rules = [r.strip() for r in s.split(";")]
        if rules and rules[-1] == "":
            rules.pop()  # a trailing ";"
        if not rules:
            return None
        for rule in rules:
            if not rule:
                raise _Unparsable(rule)
            for k, part in enumerate(_ADDITIONAL.split(rule)):
                m = _RULE.fullmatch(part.strip())
                if not m:
                    raise _Unparsable(part)
                days_s, sel = m.group("days"), m.group("sel")
                if days_s is None:
                    days, ph = set(range(7)), False
                else:
                    days, ph = _days(days_s)
                ph_any |= ph
                times = _times(sel)
                for d in days:
                    if k == 0:
                        week[d] = list(times)  # a ";" rule replaces what earlier rules said for its days
                    else:
                        week[d] = week[d] + list(times)  # a "," rule adds to them
    except _Unparsable:
        return None
    return tuple(tuple(w) for w in week), ph_any


def _orthodox_easter(year: int) -> date:
    """Eastern Orthodox Easter (Gregorian date), Meeus' Julian algorithm + the calendar offset."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    julian = date(year, month, day + 1)
    return julian + timedelta(days=(year // 100) - (year // 400) - 2)


def is_public_holiday(d: date) -> bool:
    """Bulgarian public holidays: the fixed dates and Orthodox Good Friday .. Easter Monday.
    (Weekend holidays moved to a weekday by government decision are not known.)"""
    if (d.month, d.day) in {(1, 1), (3, 3), (5, 1), (5, 6), (5, 24), (9, 6), (9, 22), (12, 24), (12, 25), (12, 26)}:
        return True
    e = _orthodox_easter(d.year)
    return e - timedelta(days=2) <= d <= e + timedelta(days=1)


def is_open(spec: str | None, when: datetime) -> bool | None:
    """True / False when ``spec`` says so for the local wall-clock ``when``; None if unknown."""
    if not isinstance(spec, str):
        return None
    sched = _schedule(spec)
    if sched is None:
        return None
    week, ph = sched
    if ph and is_public_holiday(when.date()):
        return None
    wd = when.weekday()
    minute = when.hour * 60 + when.minute
    if any(a <= minute < b for a, b in week[wd]):
        return True
    prev = week[(wd - 1) % 7]
    return any(a <= minute + 1440 < b for a, b in prev)


HORIZON_DAYS = 7


def open_until(spec: str | None, when: datetime) -> datetime | None:
    """When the open period around ``when`` ends (local wall clock, minute precision), following spans
    past midnight and back-to-back intervals (``10:00-24:00`` then ``00:00-02:00`` the next day).
    None when closed or unknown at ``when``, and when it stays open for HORIZON_DAYS (``24/7``)."""
    if is_open(spec, when) is not True:
        return None
    week, _ = _schedule(spec)
    wd = when.weekday()
    t = when.hour * 60 + when.minute
    # every interval from the day before to HORIZON_DAYS ahead, in minutes from ``when``'s midnight
    spans = sorted((a + 1440 * k, b + 1440 * k)
                   for k in range(-1, HORIZON_DAYS + 1) for a, b in week[(wd + k) % 7])
    end = t
    grew = True
    while grew:
        grew = False
        for a, b in spans:
            if a <= end < b:  # contains the time, or starts right where the open period ends so far
                end, grew = b, True
    if end - t >= HORIZON_DAYS * 1440:
        return None
    return when.replace(second=0, microsecond=0) + timedelta(minutes=end - t)
