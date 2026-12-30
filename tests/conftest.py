import pytest

import meetup.fair as fair


@pytest.fixture(autouse=True)
def _no_timetable_margins(request, monkeypatch):
    """Most tests pin exact times on the mini timetable, which were written before the planner kept margins
    against the timetable. They run with both margins at 0; tests marked ``margins`` get the real values."""
    if request.node.get_closest_marker("margins") is None:
        monkeypatch.setattr(fair, "BOARD_EARLY_S", 0)
        monkeypatch.setattr(fair, "ARRIVE_EARLY_S", 0)
