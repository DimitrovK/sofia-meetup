from meetup.rooms import RoomStore


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def make_store(ttl_s: int = 3600):
    clock = FakeClock()
    return RoomStore(ttl_s=ttl_s, clock=clock), clock


def test_two_slots_then_read_only():
    store, _ = make_store()
    room = store.create()
    slot_a, token_a = store.join(room.id)
    slot_b, token_b = store.join(room.id)
    assert (slot_a, slot_b) == ("a", "b")
    assert token_a and token_b and token_a != token_b
    assert store.join(room.id) == (None, None)
    assert store.join(room.id) == (None, None)
    stored = store.get(room.id)
    assert stored.slots["a"].token == token_a
    assert stored.slots["b"].token == token_b


def test_expiry_after_60_minutes_idle():
    store, clock = make_store()
    room = store.create()
    clock.t += 3601
    assert store.get(room.id) is None


def test_activity_extends_ttl():
    store, clock = make_store()
    room = store.create()
    clock.t += 3000
    _, token = store.join(room.id)  # successful join counts as activity
    clock.t += 3000  # 6000 s since create, but only 3000 s since last activity
    assert store.get(room.id) is not None
    assert store.set_origin(room.id, token, 42.69, 23.32) is True
    clock.t += 3000
    assert store.get(room.id) is not None
    clock.t += 3601
    assert store.get(room.id) is None


def test_get_does_not_extend_ttl():
    store, clock = make_store()
    room = store.create()
    clock.t += 3000
    assert store.get(room.id) is not None
    clock.t += 601
    assert store.get(room.id) is None


def test_sweep_deletes_only_expired_rooms():
    store, clock = make_store()
    old = store.create()
    clock.t += 3601
    fresh = store.create()
    assert store.sweep() == 1
    assert store.get(old.id) is None
    assert store.get(fresh.id) is not None
    assert store.sweep() == 0


def test_mutation_requires_token():
    store, _ = make_store()
    room = store.create()
    _, token_a = store.join(room.id)
    _, token_b = store.join(room.id)

    assert store.set_origin(room.id, "bogus", 42.0, 23.0) is False
    assert store.set_deadline(room.id, "bogus", 8 * 3600) is False
    assert store.choose(room.id, "bogus", {"id": "n7"}) is False
    assert store.set_where(room.id, "bogus", "area", "coffee", None, None) is False
    assert store.set_origin("missing-room", token_a, 42.0, 23.0) is False
    assert store.set_deadline("missing-room", token_a, None) is False
    assert store.choose("missing-room", token_a, {"id": "n7"}) is False

    assert store.set_origin(room.id, token_a, 42.6977, 23.3219) is True
    assert store.set_deadline(room.id, token_b, 8 * 3600) is True
    stored = store.get(room.id)
    assert stored.slots["a"].origin == (42.6977, 23.3219)
    assert stored.slots["b"].origin is None
    assert stored.deadline == 8 * 3600

    assert store.set_deadline(room.id, token_a, None) is True
    assert store.get(room.id).deadline is None


def test_mutation_on_expired_room_returns_false():
    store, clock = make_store()
    room = store.create()
    _, token = store.join(room.id)
    clock.t += 3601
    assert store.set_origin(room.id, token, 42.0, 23.0) is False
    assert store.get(room.id) is None


def test_choose_freezes_place():
    store, _ = make_store()
    room = store.create()
    _, token_a = store.join(room.id)
    _, token_b = store.join(room.id)
    assert (room.mode, room.cat, room.area, room.place, room.chosen) == ("anywhere", "any", None, None, None)

    seven = {"id": "n7", "name": "Seven", "cat": "coffee", "lat": 42.7, "lon": 23.3}
    assert store.choose(room.id, token_a, seven) is True
    got = store.get(room.id)
    assert got.chosen == "n7" and got.place == seven and got.mode == "place"
    assert store.choose(room.id, token_b, {"id": "n9"}) is False
    assert store.choose(room.id, token_a, {"id": "n11"}) is False
    assert store.get(room.id).chosen == "n7"


def test_set_where_until_chosen():
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    area = {"lat": 42.6977, "lon": 23.3219, "radius_m": 1200}
    assert store.set_where(room.id, token, "area", "shisha", area, None) is True
    got = store.get(room.id)
    assert (got.mode, got.cat, got.area, got.place) == ("area", "shisha", area, None)
    store.choose(room.id, token, {"id": "n1"})
    assert store.set_where(room.id, token, "anywhere", "any", None, None) is False
    assert store.get(room.id).mode == "place"


def test_where_not_in_repr():
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    store.set_where(room.id, token, "place", "any", {"lat": 42.611111, "lon": 23.311111, "radius_m": 300},
                    {"id": "pin:42.622222,23.322222", "name": "Dropped pin", "cat": "pin",
                     "lat": 42.622222, "lon": 23.322222})
    text = repr(store.get(room.id))
    assert "42.6" not in text and "23.3" not in text


def test_room_id_url_safe_and_unpredictable():
    store, _ = make_store()
    first = store.create()
    second = store.create()
    assert len(first.id) >= 10
    assert first.id != second.id
    assert all(c.isalnum() or c in "-_" for c in first.id)


def test_repr_never_contains_coordinates():
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    store.set_origin(room.id, token, 42.123456, 23.654321)
    text = repr(store.get(room.id)) + str(store.get(room.id))
    assert "42.123456" not in text
    assert "23.654321" not in text
    assert "42.12" not in text


def test_non_ascii_or_non_str_token_returns_false_not_raise():
    store, _ = make_store()
    room = store.create()
    store.join(room.id)
    for bad in ["é", "\u2603", "x" * 3 + "é", None, 123, b"bytes"]:
        assert store.set_origin(room.id, bad, 1, 2) is False
        assert store.set_deadline(room.id, bad, 60) is False
        assert store.choose(room.id, bad, {"id": "n3"}) is False
        assert store.set_where(room.id, bad, "anywhere", "food", None, None) is False
    assert store.get(room.id).chosen is None and store.get(room.id).cat == "any"
    assert store.get(room.id).slots["a"].origin is None
    assert store.get(room.id).deadline is None


def test_token_not_in_repr():
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    assert token not in repr(store.get(room.id))
    assert token not in str(store.get(room.id))
    assert token not in repr(store.get(room.id).slots["a"])


def test_join_on_expired_room_returns_none_and_deletes_it():
    store, clock = make_store()
    room = store.create()
    clock.t += 3601
    assert store.join(room.id) == (None, None)
    assert room.id not in store._rooms


def test_choose_after_expiry_returns_false():
    store, clock = make_store()
    room = store.create()
    _, token = store.join(room.id)
    clock.t += 3601
    assert store.choose(room.id, token, {"id": "n5"}) is False
    assert store.get(room.id) is None


def test_len_counts_unexpired_rooms():
    store, clock = make_store(ttl_s=60)
    store.create()
    clock.t += 30
    store.create()
    assert len(store) == 2
    clock.t += 31
    assert len(store) == 1


def test_chosen_pin_not_in_repr():
    """Review finding 7: ``chosen`` holds the same pin id as ``place``."""
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    store.choose(room.id, token, {"id": "pin:42.633333,23.344444", "name": "Dropped pin", "cat": "pin",
                                  "lat": 42.633333, "lon": 23.344444})
    text = repr(store.get(room.id))
    assert "42.63" not in text and "23.34" not in text


def test_locked_meeting_time_rules():
    store, _ = make_store()
    room = store.create()
    _, token = store.join(room.id)
    five = {"id": "n5", "name": "Five", "cat": "food", "lat": 42.7, "lon": 23.3}
    store.set_where(room.id, token, "place", "any", None, five)
    room.meet_at = 8 * 3600
    store.set_where(room.id, token, "place", "any", None, dict(five))  # same place: kept
    assert room.meet_at == 8 * 3600
    store.choose(room.id, token, five)  # choosing the shown place keeps its time
    assert room.meet_at == 8 * 3600
    assert store.set_deadline(room.id, token, 9 * 3600) and room.meet_at is None  # "Be there at" replaces it
    room2 = store.create()
    _, t2 = store.join(room2.id)
    store.set_where(room2.id, t2, "place", "any", None, five)
    room2.meet_at = 8 * 3600
    store.set_where(room2.id, t2, "place", "any", None, {**five, "id": "n6"})  # another place
    assert room2.meet_at is None
    room2.meet_at = 8 * 3600
    store.set_where(room2.id, t2, "anywhere", "any", None, {**five, "id": "n6"})
    assert room2.meet_at is None
    room2.meet_at = 8 * 3600
    store.choose(room2.id, t2, {"id": "n9"})  # a place other than the one shown in place mode
    assert room2.meet_at is None
