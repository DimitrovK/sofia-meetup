from datetime import date, datetime, timedelta

import pytest

from meetup.hours import is_open, is_public_holiday

# 2027-01-04 is a Monday, and that week has no public holiday
DAYS = {name: date(2027, 1, 4 + i) for i, name in enumerate(["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"])}


def at(day: str, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    d = DAYS[day]
    return datetime(d.year, d.month, d.day, h, m)


@pytest.mark.parametrize("spec,day,t,want", [
    ("24/7", "Su", "03:00", True),
    ("Mo-Su 10:00-22:00", "We", "09:59", False),
    ("Mo-Su 10:00-22:00", "We", "10:00", True),
    ("Mo-Su 10:00-22:00", "We", "21:59", True),
    ("Mo-Su 10:00-22:00", "We", "22:00", False),
    ("10:00-22:00", "Su", "20:00", True),
    ("11:00-23:00", "Mo", "23:30", False),
    ("Mo-Fr 08:00-17:00", "Sa", "12:00", False),
    ("Mo-Fr 08:00-17:00", "Fr", "12:00", True),
    ("Mo-Fr 08:00-17:00; Sa-Su off", "Su", "12:00", False),
    ("Mo-Fr 08:00-22:00; Sa,Su 10:00-22:00", "Sa", "09:00", False),
    ("Mo-Fr 08:00-22:00; Sa,Su 10:00-22:00", "Fr", "09:00", True),
    ("Mo,We,Fr 10:00-14:00", "We", "11:00", True),
    ("Mo,We,Fr 10:00-14:00", "Tu", "11:00", False),
    ("Tu-Su 11:00-22:00", "Mo", "20:00", False),
    ("Fr-Mo 18:00-23:00", "Su", "20:00", True),
    ("Fr-Mo 18:00-23:00", "Mo", "20:00", True),
    ("Fr-Mo 18:00-23:00", "We", "20:00", False),
    ("Mo-Su 10:00-14:00,18:00-22:00", "Tu", "15:00", False),
    ("Mo-Su 10:00-14:00,18:00-22:00", "Tu", "19:00", True),
    ("Mo-Su 12:00-24:00", "Th", "23:59", True),
    ("Mo-Su 12:00-24:00", "Fr", "00:00", False),
    ("Mo-Su 11:00-00:00", "Th", "23:30", True),
    ("Mo-Su 00:00-24:00", "Th", "04:00", True),
    ("Mo-Sa 10:00-21:00; Su off", "Su", "12:00", False),
    ("Mo-Sa 10:00-21:00; Su closed", "Su", "12:00", False),
    ("Mo-Su,PH 11:00-22:00", "Su", "20:00", True),
    ("PH,Mo-Su 10:00-22:00", "Mo", "23:00", False),
    ("Mo-Su 10:00-22:00; PH off", "Tu", "12:00", True),
    ("mo-fr 09:00-18:00", "Tu", "12:00", True),
    ("8:00-20:00", "Tu", "08:30", True),
    ("Mo-Fr 08:00 - 20:00", "Tu", "19:00", True),
    ("Mo-Su 10:00-22:00;", "Tu", "12:00", True),
    ("Mo-Fr 08:00-20:00, Sa 09:00-14:00", "Sa", "10:00", True),
    ("Mo-Fr 08:00-20:00, Sa 09:00-14:00", "Su", "10:00", False),
    ("Fr-Sa 11:30-23:30; Mo-Th,Su 11:30-22:30", "Sa", "23:00", True),
    ("Fr-Sa 11:30-23:30; Mo-Th,Su 11:30-22:30", "Su", "23:00", False),
    # later rules override earlier ones for the days they name
    ("Mo-Su 10:00-22:00; We 12:00-14:00", "We", "11:00", False),
    ("Mo-Su 10:00-22:00; We 12:00-14:00", "Th", "11:00", True),
    ("Mo-Su 10:00-22:00; We off", "We", "12:00", False),
])
def test_basic(spec, day, t, want):
    assert is_open(spec, at(day, t)) is want


@pytest.mark.parametrize("spec,day,t,want", [
    ("Mo-Su 18:00-02:00", "Tu", "01:30", True),   # Monday's night
    ("Mo-Su 18:00-02:00", "Tu", "02:00", False),
    ("Mo-Su 18:00-02:00", "Tu", "17:00", False),
    ("Fr-Sa 22:00-04:00", "Sa", "03:00", True),   # Friday's night
    ("Fr-Sa 22:00-04:00", "Su", "03:00", True),   # Saturday's night
    ("Fr-Sa 22:00-04:00", "Mo", "03:00", False),  # Sunday has no rule
    ("Fr-Sa 22:00-04:00", "Fr", "03:00", False),  # Thursday has no rule
    ("Mo-Su 10:00-26:00", "We", "01:00", True),
    ("Mo-Su 10:00-26:00", "We", "02:00", False),
    ("Fr 20:00-26:00", "Sa", "01:59", True),
    ("Fr 20:00-26:00", "Fr", "01:00", False),
    # the night belongs to the previous day's rule, even when a later rule closes the next day
    ("Mo-Sa 10:00-02:00; Su off", "Su", "01:00", True),
    ("Mo-Sa 10:00-02:00; Su off", "Mo", "01:00", False),
    ("20:00-04:00", "Mo", "03:00", True),
    ("Mo-Su 10:00-03:00", "Th", "12:00", True),
])
def test_after_midnight(spec, day, t, want):
    assert is_open(spec, at(day, t)) is want


@pytest.mark.parametrize("spec", [
    "", "yes", "by appointment", "Mo-Fr", "Mo-Su 10:00+", "Mo-Su sunrise-sunset",
    "Jan-Mar 10:00-18:00", "Mo-Su 10:00-22:00 \"summer only\"", "Mo-Fr 08:00-18:00 || \"call\"",
    "week 1-26 Mo-Fr 08:00-17:00", "Mo[1] 10:00-12:00", "Mo-Su 25:00-26:00", "Mo-Su 10:00-10:00",
    "Mo-Su 10:61-12:00", "Mo-Su 10:00-50:00", "Xx 10:00-12:00", "Mo-Fr 08:00-12:00 off", ";",
    "Mo-Su 10:00-22:00;; Su off", "SH off; Mo-Su 10:00-20:00", "Mo-Fr 10-18",
])
def test_unknown(spec):
    assert is_open(spec, at("Tu", "12:00")) is None


def test_none_and_garbage_types():
    assert is_open(None, at("Tu", "12:00")) is None


def test_public_holidays():
    assert is_public_holiday(date(2026, 12, 25))
    assert is_public_holiday(date(2026, 3, 3))
    assert is_public_holiday(date(2026, 4, 10))  # Orthodox Good Friday (Easter 2026-04-12)
    assert is_public_holiday(date(2026, 4, 13))  # Easter Monday
    assert not is_public_holiday(date(2026, 4, 14))
    assert not is_public_holiday(date(2026, 12, 27))


def test_ph_on_a_holiday_is_unknown():
    xmas = datetime(2026, 12, 25, 20, 0)  # a Friday
    assert is_open("Mo-Su 10:00-22:00; PH off", xmas) is None
    assert is_open("Mo-Su,PH 10:00-22:00", xmas) is None
    assert is_open("Mo-Su 10:00-22:00", xmas) is True  # no PH rule: the weekday's hours
    assert is_open("Mo-Su 10:00-22:00; PH off", datetime(2026, 12, 27, 20, 0)) is True


from meetup.hours import open_until  # noqa: E402


@pytest.mark.parametrize("spec,day,t,want", [
    ("Mo-Su 10:00-22:00", "We", "20:00", ("We", "22:00")),
    ("Mo-Su 10:00-20:15", "We", "20:00", ("We", "20:15")),
    ("Mo-Su 10:00-14:00,18:00-22:00", "We", "12:00", ("We", "14:00")),
    ("Mo-Su 18:00-02:00", "We", "23:00", ("Th", "02:00")),
    ("Mo-Su 18:00-02:00", "Th", "01:00", ("Th", "02:00")),  # Wednesday's night
    ("Mo-Su 11:00-00:00", "We", "20:00", ("Th", "00:00")),
    ("Mo-Su 10:00-26:00", "We", "23:30", ("Th", "02:00")),
    # back-to-back: open until midnight, then from midnight the next day
    ("Mo-Fr 10:00-24:00; Sa 00:00-03:00", "Fr", "21:00", ("Sa", "03:00")),
    ("Mo-Su 00:00-24:00; Su 08:00-20:00", "Sa", "12:00", ("Sa", "24:00")),
])
def test_open_until(spec, day, t, want):
    d, hhmm_ = want
    h, m = map(int, hhmm_.split(":"))
    got = open_until(spec, at(day, t))
    expect = datetime(DAYS[d].year, DAYS[d].month, DAYS[d].day) + timedelta(hours=h, minutes=m)
    assert got == expect


@pytest.mark.parametrize("spec,day,t", [
    ("24/7", "We", "12:00"),                 # never closes within the horizon
    ("Mo-Su 00:00-24:00", "We", "12:00"),
    ("Mo-Su 10:00-22:00", "We", "23:00"),    # closed
    ("Mo-Su 10:00-22:00 \"x\"", "We", "12:00"),  # unknown
    (None, "We", "12:00"),
])
def test_open_until_none(spec, day, t):
    assert open_until(spec, at(day, t)) is None
