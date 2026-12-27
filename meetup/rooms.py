"""In-memory two-person meet-up rooms.

Single asyncio loop, plain dict, no locking. Coordinates are kept on the
slot but never shown in ``repr``/``str`` so they cannot leak into logs (the
"where" area, place and chosen id are hidden from ``repr`` too: a dropped pin may be a home).
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Literal

Side = Literal["a", "b"]
SIDES: tuple[Side, Side] = ("a", "b")


@dataclass
class Slot:
    token: str = field(repr=False)
    origin: tuple[float, float] | None = field(default=None, repr=False)


@dataclass
class Room:
    id: str
    slots: dict[Side, Slot | None] = field(default_factory=lambda: {"a": None, "b": None})
    deadline: int | None = None
    # where to meet: mode "anywhere"|"area"|"place", category, area {lat, lon, radius_m},
    # place {id, name, cat, lat, lon} (the resolved meeting point in place mode)
    mode: str = "anywhere"
    cat: str = "any"
    area: dict | None = field(default=None, repr=False)
    place: dict | None = field(default=None, repr=False)
    chosen: str | None = field(default=None, repr=False)  # id of the place fixed by "choose" (may be a pin)
    # the locked meeting time (seconds from 00:00, like ``deadline``) once a place is fixed without a
    # deadline; an explicit deadline change replaces it, a change of place clears it
    meet_at: int | None = None
    last_active: float = 0.0


def _pid(place: dict | None) -> str | None:
    return place["id"] if place else None


class RoomStore:
    def __init__(self, ttl_s: int = 3600, clock: Callable[[], float] = time.monotonic):
        self._ttl_s = ttl_s
        self._clock = clock
        self._rooms: dict[str, Room] = {}

    def _expired(self, room: Room) -> bool:
        return self._clock() - room.last_active >= self._ttl_s

    def _live(self, room_id: str) -> Room | None:
        """Return the room if present and unexpired; delete it if expired."""
        room = self._rooms.get(room_id)
        if room is None:
            return None
        if self._expired(room):
            del self._rooms[room_id]
            return None
        return room

    def _touch(self, room: Room) -> None:
        room.last_active = self._clock()

    @staticmethod
    def _slot_for_token(room: Room, token: object) -> Slot | None:
        # compare_digest raises TypeError on non-ASCII str and on non-str input;
        # bad tokens must read as "no slot", never as an error.
        if not isinstance(token, str) or not token.isascii():
            return None
        for side in SIDES:
            slot = room.slots[side]
            if slot is not None and secrets.compare_digest(slot.token, token):
                return slot
        return None

    def create(self) -> Room:
        room = Room(id=secrets.token_urlsafe(8), last_active=self._clock())
        self._rooms[room.id] = room
        return room

    def get(self, room_id: str) -> Room | None:
        return self._live(room_id)

    def join(self, room_id: str) -> tuple[Side | None, str | None]:
        room = self._live(room_id)
        if room is None:
            return (None, None)
        for side in SIDES:
            if room.slots[side] is None:
                token = secrets.token_urlsafe(16)
                room.slots[side] = Slot(token=token)
                self._touch(room)
                return (side, token)
        return (None, None)

    def _authorize(self, room_id: str, token: str) -> tuple[Room, Slot] | None:
        room = self._live(room_id)
        if room is None:
            return None
        slot = self._slot_for_token(room, token)
        if slot is None:
            return None
        return room, slot

    def set_origin(self, room_id: str, token: str, lat: float, lon: float) -> bool:
        auth = self._authorize(room_id, token)
        if auth is None:
            return False
        room, slot = auth
        slot.origin = (lat, lon)
        self._touch(room)
        return True

    def set_deadline(self, room_id: str, token: str, seconds: int | None) -> bool:
        auth = self._authorize(room_id, token)
        if auth is None:
            return False
        room, _ = auth
        room.deadline = seconds
        room.meet_at = None  # an explicit "Be there at" replaces a locked meeting time
        self._touch(room)
        return True

    def set_where(self, room_id: str, token: str, mode: str, cat: str, area: dict | None,
                  place: dict | None) -> bool:
        """Change where to meet; refused (False) once a place has been chosen."""
        auth = self._authorize(room_id, token)
        if auth is None:
            return False
        room, _ = auth
        if room.chosen is not None:
            return False
        if mode != "place" or _pid(place) != _pid(room.place) or room.mode != "place":
            room.meet_at = None  # another target: its meeting time is computed afresh
        room.mode, room.cat, room.area, room.place = mode, cat, area, place
        self._touch(room)
        return True

    def choose(self, room_id: str, token: str, place: dict) -> bool:
        """Fix the meeting place (a dict with at least "id"); only once per room. Mode becomes "place"."""
        auth = self._authorize(room_id, token)
        if auth is None:
            return False
        room, _ = auth
        if room.chosen is not None:
            return False
        if room.mode != "place" or _pid(room.place) != place["id"]:
            room.meet_at = None
        room.mode, room.place, room.chosen = "place", place, place["id"]
        self._touch(room)
        return True

    def __len__(self) -> int:
        """Number of unexpired rooms."""
        return sum(1 for room in self._rooms.values() if not self._expired(room))

    def live_rooms(self) -> list[Room]:
        """Unexpired rooms (a snapshot list)."""
        return [room for room in self._rooms.values() if not self._expired(room)]

    def sweep(self) -> int:
        expired = [rid for rid, room in self._rooms.items() if self._expired(room)]
        for rid in expired:
            del self._rooms[rid]
        return len(expired)
