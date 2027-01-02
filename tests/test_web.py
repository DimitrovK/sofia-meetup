"""web/legs.js: display helpers, run under Node when it is installed."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

LEGS_JS = Path(__file__).resolve().parent.parent / "web" / "legs.js"
NODE = shutil.which("node")


def merge(legs):
    script = f"const {{ mergeWalks }} = require({json.dumps(str(LEGS_JS))});" \
             f"process.stdout.write(JSON.stringify(mergeWalks({json.dumps(legs)})));"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def walk(dep, arr, path=None):
    return {"kind": "walk", "dep": dep, "arr": arr, "path": path or [[0, 0], [1, 1]]}


def ride(route, dep, arr):
    return {"kind": "ride", "route": route, "dep": dep, "arr": arr, "path": [[1, 1], [2, 2]]}


needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")


@needs_node
def test_adjacent_walks_merge_into_one():
    got = merge([walk("20:26", "20:31"), walk("20:31", "20:32"), ride("94", "20:35", "20:50")])
    assert [(l["kind"], l["dep"], l["arr"]) for l in got] == [("walk", "20:26", "20:32"), ("ride", "20:35", "20:50")]


@needs_node
def test_walks_separated_by_a_ride_stay_apart():
    legs = [walk("08:00", "08:05"), ride("M1", "08:06", "08:20"), walk("08:20", "08:24")]
    assert merge(legs) == legs


@needs_node
def test_merge_keeps_the_input_unchanged_and_joins_paths():
    legs = [walk("20:26", "20:31", [[0, 0], [1, 1]]), walk("20:31", "20:32", [[1, 1], [2, 2]]),
            walk("20:32", "20:40", [[2, 2], [3, 3]])]
    got = merge(legs)
    assert len(got) == 1 and got[0]["dep"] == "20:26" and got[0]["arr"] == "20:40"
    assert got[0]["path"] == [[0, 0], [1, 1], [2, 2], [3, 3]]


@needs_node
def test_empty():
    assert merge([]) == []


def test_index_loads_legs_before_app():
    html = (LEGS_JS.parent / "index.html").read_text()
    assert html.index("/static/legs.js") < html.index("/static/app.js")


# ---- ready-plan helpers (web/legs.js) and static page checks

WEB = LEGS_JS.parent


def js(expr):
    """Evaluate a JS expression with every legs.js export in scope; returns the JSON-decoded value."""
    script = f"const L = require({json.dumps(str(LEGS_JS))}); with (L) {{ process.stdout.write(JSON.stringify({expr})); }}"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@needs_node
def test_vehicle_warning_on_missing_or_old_positions():
    assert js("[null, 0, 60, 61, 180].map(vehicleWarning)") == [
        "Live positions unavailable", "", "", "Live positions are 1 min old", "Live positions are 3 min old"
    ]


@needs_node
def test_timetable_fallback_undoes_delay_across_midnight():
    dep = dict(live=True, scheduled="23:59", predicted="00:03", sched_s=86340, pred_s=86580,
               in_s=300, walk_s=45, allow_s=60, spare_s=195, stops_away=2, vehicle_id="bus")
    scheduled = dict(dep, live=False, predicted=None, pred_s=None, in_s=60, allow_s=0, spare_s=15,
                     stops_away=None, vehicle_id=None)
    assert js(f"timetableDeparture({json.dumps(dep)})") == scheduled
    assert js(f"timetableDeparture({json.dumps(scheduled)})") == scheduled


@needs_node
def test_countdown_wording_and_midnight():
    assert js("minutesUntil('00:10', 23*60+50)") == 20  # after midnight
    assert js("minutesUntil('23:55', 5)") == -10  # yesterday evening, seen just after midnight
    assert js("minutesUntil('18:32', 18*60+20)") == 12
    assert js("countdownText(12)") == "Leave in 12 min"
    assert js("countdownText(75)") == "Leave in 1 h 15 min"
    assert js("countdownText(0)") == "Leave now"
    assert js("countdownText(-3)") == "You should have left 3 min ago"


@needs_node
def test_meet_date_today_or_tomorrow():
    assert js("meetDate('19:00', {y:2026, mo:12, d:27, min:18*60})") == {"y": 2026, "mo": 12, "d": 27}
    assert js("meetDate('00:30', {y:2026, mo:12, d:31, min:23*60})") == {"y": 2027, "mo": 1, "d": 1}
    assert js("meetDate('17:00', {y:2026, mo:12, d:27, min:18*60})") == {"y": 2026, "mo": 12, "d": 27}  # passed, today


@needs_node
def test_final_walk_and_steps():
    plan = {"leave_at": "18:30", "arrive_at": "18:58", "legs": [
        {"kind": "walk", "from_name": None, "to_name": "Lyulin", "dep": "18:30", "arr": "18:36", "path": [[0, 0]]},
        {"kind": "ride", "route": "M1", "headsign": "Business Park", "from_name": "Lyulin", "to_name": "Serdica",
         "dep": "18:38", "arr": "18:52", "path": [[0, 0], [1, 1]]},
        {"kind": "walk", "from_name": "Serdica", "to_name": "Café X", "dep": "18:52", "arr": "18:58", "path": [[1, 1], [2, 2]]}]}
    assert js(f"finalWalk({json.dumps(plan)})") == {"min": 6, "from": "Serdica"}
    assert js(f"planSteps({json.dumps(plan)}, 'Café X')") == [
        "18:30 walk 6 min to Lyulin", "18:38 M1 toward Business Park from Lyulin, get off at Serdica (18:52)",
        "18:52 walk 6 min to Café X"]
    direct = {"legs": [{"kind": "walk", "from_name": None, "to_name": "Café X", "dep": "18:50", "arr": "18:58",
                        "path": [[2, 2]]}]}
    assert js(f"finalWalk({json.dumps(direct)})") is None


@needs_node
def test_ics_event():
    ics = js("buildIcs({name: 'Kafe; Ring, Mall', lat: 42.65, lon: 23.31, meetAt: '00:30', leaveAt: '23:50',"
             " steps: ['23:50 walk 5 min to Лъвов мост, the long Cyrillic name that has to be folded over lines'],"
             " link: 'http://x/r/abc', now: {y:2026, mo:12, d:31, min:23*60}, uid: 'abc-a@x',"
             " stamp: new Date(Date.UTC(2026, 11, 31, 21, 0, 0))})")
    assert ics.endswith("\r\n") and "\n" not in ics.replace("\r\n", "")
    unfolded = ics.replace("\r\n ", "")
    lines = unfolded.split("\r\n")
    assert "DTSTART:20270101T003000" in lines and "DTEND:20270101T013000" in lines  # floating, tomorrow
    assert "SUMMARY:Meet at Kafe\\; Ring\\, Mall" in lines
    assert "TRIGGER:-PT40M" in lines  # alarm at the leave time
    assert "DTSTAMP:20261231T210000Z" in lines
    assert all(len(l.encode()) <= 75 for l in ics.split("\r\n"))


@needs_node
def test_share_text():
    assert js("shareText('Ring Mall', '19:00', 'https://m/r/x')") == "Let's meet at Ring Mall at 19:00 — https://m/r/x"


def test_page_has_where_panel_and_ready_plan():
    html = (WEB / "index.html").read_text()
    for el in ("mode-anywhere", "mode-area", "mode-place", 'data-cat="coffee"', 'data-cat="station"',
               'id="btn-centre"', 'id="btn-pick-area"', 'id="radius"', 'id="place-q"', 'id="btn-pin-place"',
               'id="deadline"', "Be there at", 'id="ready"'):
        assert el in html, el
    assert "Places © OpenStreetMap contributors, ODbL" in html
    assert "CC-BY-4.0" in html


def test_client_uses_new_protocol():
    app = (WEB / "app.js").read_text()
    assert "/api/places/search" in app
    assert 'type: "where"' in app and "no_places_in_area" in app
    assert 'send({ type: "choose", id })' in app
    assert "stop_id: s.stop_id" not in app  # v1 choose
    assert "window.__dev" in app and "where: (msg)" in app
    assert "250" in app  # search debounce


# ---- final-review fixes: stale plans, choose while computing, per-person status, reconnecting


def _st(**kw):
    base = {"chosen": None, "where": {"mode": "anywhere", "place": None}, "suggestions": [], "computing": False}
    return {**base, **kw}


@needs_node
def test_ready_suggestion_is_only_the_fixed_place():
    old = [{"id": "dip"}, {"id": "zoe"}]
    # switched to Place mode "w1": the server's first state still lists the old places -> no ready plan yet
    st = _st(where={"mode": "place", "place": {"id": "w1"}}, suggestions=old, computing=True)
    assert js(f"readySuggestion({json.dumps(st)})") is None
    st = _st(where={"mode": "place", "place": {"id": "w1"}}, suggestions=[{"id": "w1"}])
    assert js(f"readySuggestion({json.dumps(st)})") == {"id": "w1"}
    st = _st(chosen="zoe", where={"mode": "place", "place": {"id": "zoe"}}, suggestions=old)
    assert js(f"readySuggestion({json.dumps(st)})") == {"id": "zoe"}
    assert js(f"readySuggestion({json.dumps(_st(suggestions=old))})") is None  # not ready


@needs_node
def test_choose_never_while_busy():
    old = [{"id": "dip"}, {"id": "zoe"}]
    st = _st(suggestions=old)
    assert js(f"chooseId({json.dumps(st)}, 1, false)") == "zoe"
    assert js(f"chooseId({json.dumps(st)}, 1, true)") is None
    assert js(f"isBusy({json.dumps(st)}, null)") is False
    assert js(f"isBusy({json.dumps(st)}, {{mode: 'place'}})") is True
    assert js(f"isBusy({json.dumps(_st(computing=True))}, null)") is True
    stale = _st(where={"mode": "place", "place": {"id": "w1"}}, suggestions=old)
    assert js(f"chooseId({json.dumps(stale)}, 0, false)") is None  # never the old list's first card
    ready = _st(where={"mode": "place", "place": {"id": "w1"}}, suggestions=[{"id": "w1"}])
    assert js(f"chooseId({json.dumps(ready)}, 0, false)") == "w1"
    assert js(f"chooseId({json.dumps({**ready, 'chosen': 'w1'})}, 0, false)") is None


@needs_node
def test_plan_status_wording():
    plan = {"leave_at": "08:09", "frozen": False}
    gone = {"leave_at": "08:09", "frozen": True}
    assert js(f"planStatus({json.dumps(plan)}, '09:00', 8*60, true)") == {"cls": "", "text": "Leave in 9 min"}
    assert js(f"planStatus({json.dumps(gone)}, '09:00', 8*60+12, true)") == {
        "cls": "late", "text": "You should have left 3 min ago"}
    assert js(f"planStatus({json.dumps(gone)}, '09:00', 8*60+12, false)")["text"] == "On the way"
    assert js(f"planStatus({json.dumps(plan)}, '09:00', 8*60, false)")["text"] == "Leaves in 9 min"
    assert js("planStatus(null, '09:00', 8*60+12, true)")["text"] == "You can't make it by 09:00 any more"
    assert js("planStatus(null, '09:00', 8*60+12, false)")["text"] == "They can't make it by 09:00 any more"
    assert js(f"planStatus({json.dumps(gone)}, '09:00', 9*60+5, true)")["text"] == "The meeting time has passed"


@needs_node
def test_nothing_is_sent_while_reconnecting():
    assert js("canSend(1, true)") is True
    assert js("canSend(0, true)") is False  # CONNECTING
    assert js("canSend(3, false)") is False  # CLOSED
    assert js("canSend(1, false)") is False  # open, but no hello yet


def test_client_rejects_visibly_when_not_connected():
    app = (WEB / "app.js").read_text()
    assert "Not connected, try again in a moment." in app
    assert "That place can't be used, pick another." in app
    # where: the draft is set only after the message actually went out
    body = app[app.index("function sendWhere"):app.index("// ----", app.index("function sendWhere"))]
    assert body.index("if (!send(") < body.index("room.draft = w")
    assert "const isReady" not in app  # defined once, in legs.js (both are classic scripts)


@needs_node
def test_open_badge():
    assert js('openBadge({meet_at: "20:00", open_at_meet: true})') == {"cls": "open", "text": "Open at 20:00"}
    assert js('openBadge({meet_at: "20:00", open_at_meet: false})') == {
        "cls": "closed", "text": "May be closed at 20:00"}
    assert js('openBadge({meet_at: "20:00", open_at_meet: null})') is None
    assert js('openBadge({meet_at: "20:00"})') is None
    assert js('openBadge({meet_at: "20:00", open_at_meet: true, closes_at: "20:15"})') == {
        "cls": "closed", "text": "Closes at 20:15"}
    assert js('openBadge({meet_at: "20:00", open_at_meet: true, closes_at: null})')["text"] == "Open at 20:00"


@needs_node
def test_search_labels():
    lines = [{"name": n, "type": 3} for n in ("1", "10", "12", "13", "15", "27", "72")]
    got = js(f'lineChips({json.dumps([{"name": "M2", "type": 1}] + lines)})')
    assert got == {"shown": [{"name": "M2", "type": 1}] + lines[:5], "more": 2}
    assert js('lineChips(undefined)') == {"shown": [], "more": 0}
    assert js('resultSub({cat: "coffee", area: "NDK"}, "Coffee")') == "Coffee · near NDK"
    assert js('resultSub({cat: "landmark", area: null}, "Landmark")') == "Landmark"


# ---- Ask box helpers (web/ask.js)

ASK_JS = WEB / "ask.js"


def ask(expr):
    script = f"const A = require({json.dumps(str(ASK_JS))}); with (A) {{ process.stdout.write(JSON.stringify({expr})); }}"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def _meetup(**f):
    fields = {"cat": "coffee", "mode": "anywhere", "deadline": None, "area": None, "place_id": None, **f}
    return {"intent": "meetup", "fields": fields, "candidates": [], "error": None}


@needs_node
def test_ask_chips_meetup():
    r = _meetup(mode="area", deadline="19:00", area={"lat": 1, "lon": 2, "radius_m": 900}, area_name="Лозенец")
    assert ask(f"askChips({json.dumps(r)})") == [
        {"label": "Coffee", "kind": "cat"}, {"label": "Area: Лозенец", "kind": "where"},
        {"label": "Be there 19:00", "kind": "time"}]
    assert ask(f"askChips({json.dumps(_meetup(cat='any'))})") == [{"label": "Any place", "kind": "cat"}]
    r = _meetup(cat="station", mode="area", area={"lat": 1, "lon": 2, "radius_m": 900})
    assert ask(f"askChips({json.dumps(r)})")[1] == {"label": "Area", "kind": "where"}
    r = _meetup(mode="place", place_id="osm:1", place_name="Café X")
    assert ask(f"askChips({json.dumps(r)})")[1] == {"label": "Place: Café X", "kind": "where"}


@needs_node
def test_ask_chips_line_stop_unknown():
    line = {"intent": "line", "fields": {"route_id": "R94", "name": "94"}, "candidates": [], "error": None}
    assert ask(f"askChips({json.dumps(line)})") == [{"label": "Line 94", "kind": "line"}]
    stop = {"intent": "stop", "fields": {"stop_id": "s1", "name": "Орлов мост", "lat": 1, "lon": 2},
            "candidates": [], "error": None}
    assert ask(f"askChips({json.dumps(stop)})") == [{"label": "Stop: Орлов мост", "kind": "stop"}]
    unk = {"intent": "unknown", "fields": {}, "candidates": [], "error": None}
    assert ask(f"askChips({json.dumps(unk)})") == []
    bad = {"intent": "line", "fields": {}, "candidates": [], "error": "not_found"}
    assert ask(f"askChips({json.dumps(bad)})") == []


@needs_node
def test_ask_error_wording():
    e = lambda r: ask(f"askError({json.dumps(r)})")  # noqa: E731
    assert e({"intent": "unknown", "fields": {}, "candidates": [], "error": None}) == "Couldn't read that"
    assert e({"error": "bad_text"}) == "Couldn't read that"
    assert e({"intent": "line", "fields": {}, "candidates": [], "error": "not_found"}) == "Couldn't find that line"
    assert e({"intent": "stop", "fields": {}, "candidates": [], "error": "not_found"}) == "Couldn't find that stop"
    assert e({"intent": "meetup", "fields": {}, "candidates": [], "error": "not_found"}) == "Couldn't find that place"
    assert e({"intent": "meetup", "fields": {"deadline": None}, "candidates": [], "error": "time_passed"}) \
        == "That time has passed"
    assert ask("askError({status: 429})") == "Too many requests, try in a minute"
    assert ask("askError({status: 502})") == "The assistant is unavailable"
    assert ask("askError({status: 503})") == "The assistant is unavailable"
    assert ask("askError(_meetupOk)".replace("_meetupOk", json.dumps(_meetup()))) is None


@needs_node
def test_ask_uses_display_names_and_wanted_time():
    r = _meetup(mode="area", area={"lat": 1, "lon": 2, "radius_m": 9}, area_name="Лозенец")
    assert ask(f"askChips({json.dumps(r)})")[1]["label"] == "Area: Лозенец"
    r = _meetup(mode="place", place_id="p", place_name="Ринг Мол")
    assert ask(f"askChips({json.dumps(r)})")[1]["label"] == "Place: Ринг Мол"
    e = {"intent": "meetup", "fields": {"deadline": None, "deadline_wanted": "09:00"}, "candidates": [],
         "error": "time_passed"}
    assert ask(f"askError({json.dumps(e)})") == "09:00 has passed"


@needs_node
def test_ask_pending_and_picking():
    r = {"intent": "meetup", "fields": {"cat": "food", "mode": "place", "deadline": None, "area": None,
                                       "place_id": None},
         "candidates": [{"id": "osm:1", "name": "Café X", "kind": "place", "cat": "coffee"}], "error": None}
    assert ask(f"needsPick({json.dumps(r)})") is True
    picked = ask(f"pickCandidate({json.dumps(r)}, 0)")
    assert picked["fields"]["place_id"] == "osm:1" and picked["fields"]["place_name"] == "Café X"
    assert picked["candidates"] == [] and picked["error"] is None
    assert ask(f"needsPick({json.dumps(picked)})") is False
    line = {"intent": "line", "fields": {}, "candidates": [{"id": "R9", "name": "9", "kind": "line", "type": 3}],
            "error": None}
    p = ask(f"pickCandidate({json.dumps(line)}, 0)")
    assert p["fields"] == {"route_id": "R9", "name": "9"}
    stop = {"intent": "stop", "fields": {}, "candidates": [{"id": "s1", "name": "A", "kind": "stop", "lat": 1, "lon": 2}],
            "error": None}
    assert ask(f"pickCandidate({json.dumps(stop)}, 0)")["fields"] == {"stop_id": "s1", "name": "A", "lat": 1, "lon": 2}
    # a district-area hit with no candidates needs no pick; applyPatch maps fields to a sendWhere patch
    assert ask(f"needsPick({json.dumps(_meetup())})") is False
    patch = ask(f"meetupPatch({json.dumps(_meetup(mode='place', place_id='osm:1', place_name='Café X'))})")
    assert patch == {"mode": "place", "cat": "coffee", "area": None, "place": {"id": "osm:1", "name": "Café X"}}
    patch = ask(f"meetupPatch({json.dumps(_meetup(mode='area', area={'lat': 1, 'lon': 2, 'radius_m': 5}))})")
    assert patch["place"] is None and patch["area"]["radius_m"] == 5


def test_index_loads_ask_before_app():
    html = (WEB / "index.html").read_text()
    assert html.index("/static/ask.js") < html.index("/static/app.js")
    assert 'id="ask"' in html
    assert html.index('id="ask"') < html.index('id="start"')  # outside #start: visible in a room too


def test_ask_apply_guards_present_in_app_js():
    app = (WEB / "app.js").read_text()
    for needle in ("askBusy", "Reading…", "Only the two people in the room can do that.",
                   "Could not start a meet-up, please try again.", "askPending = null", "if (!m.slot && askPending)"):
        assert needle in app, needle
    assert "input.placeholder" not in app  # "Reading…" is a status line, not the placeholder


def test_transit_status_region_and_keyboard_handlers():
    html = (WEB / "index.html").read_text()
    assert 'id="transit-status" role="status"' in html
    for sid in ("near", "catch"):
        tag = html[html.index(f'id="{sid}"'):].split(">", 1)[0]
        assert "aria-live" not in tag, sid
    app = (WEB / "app.js").read_text()
    assert 'addEventListener("keydown"' in app and 'ev.key !== "Escape"' in app
    assert "isContentEditable" in app  # Escape leaves text fields alone


@needs_node
def test_timetable_fallback_without_walk_time():
    dep = dict(live=True, scheduled="10:00", predicted="10:02", sched_s=36000, pred_s=36120,
               in_s=300, walk_s=None, allow_s=60, spare_s=None, stops_away=2, vehicle_id="bus")
    out = js(f"timetableDeparture({json.dumps(dep)})")
    assert out["in_s"] == 180 and out["spare_s"] is None and out["live"] is False and out["vehicle_id"] is None


@needs_node
def test_timetable_fallback_can_turn_a_row_into_the_past():
    # pickDepartures (transit.js, needs the DOM) drops in_s < 0 after this; test the helper it relies on.
    dep = dict(live=True, scheduled="10:00", predicted="10:05", sched_s=36000, pred_s=36300,
               in_s=120, walk_s=60, allow_s=0, spare_s=60, stops_away=1, vehicle_id="bus")
    out = js(f"timetableDeparture({json.dumps(dep)})")
    assert out["in_s"] == -180 and out["spare_s"] == -240


@needs_node
def test_stale_threshold_is_one_constant():
    assert js("[STALE_S, vehicleWarning(STALE_S), vehicleWarning(STALE_S + 1)]") == [60, "", "Live positions are 1 min old"]
