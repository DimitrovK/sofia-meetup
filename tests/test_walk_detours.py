"""Small, offline witnesses for the walking comparison in lab/."""
import gzip

from lab.walk_detours import Grid, advice, barrier, read_map, route, summarize, walkable
from meetup.walk import walk_seconds


def test_pedestrian_access_and_barriers():
    assert walkable({"highway": "residential"})
    assert walkable({"highway": "service", "access": "private", "foot": "yes"})
    assert not walkable({"highway": "path", "foot": "no"})
    assert not walkable({"highway": "service", "access": "private"})
    assert not walkable({"highway": "motorway_link"})
    assert barrier({"highway": "motorway_link"}) == "motorway"
    assert barrier({"waterway": "river"}) == "river"
    assert barrier({"railway": "rail", "tunnel": "yes"}) is None


def test_snap_checks_neighbouring_cells_and_distance():
    grid = Grid(30)
    grid.add((31, 0), 1)
    grid.add((1, 0), 2)
    assert grid.nearest((29, 0)) == (1, 2)
    assert grid.nearest((61, 0)) == (1, 30)
    assert grid.nearest((62, 0)) is None


def test_way_crossings_need_a_shared_node(tmp_path):
    # A 100 m detour joins 1 and 4. A shorter private link and a crossing
    # between different levels of the map must not connect the paths.
    path = tmp_path / "toy.osm.gz"
    xml = b"""<osm>
      <node id="1" lat="0" lon="0"/><node id="2" lat="0" lon="40"/>
      <node id="3" lat="20" lon="40"/><node id="4" lat="20" lon="0"/>
      <node id="5" lat="10" lon="20"/><node id="6" lat="10" lon="60"/>
      <way><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/>
        <tag k="highway" v="path"/></way>
      <way><nd ref="1"/><nd ref="4"/><tag k="highway" v="service"/>
        <tag k="access" v="private"/></way>
      <way><nd ref="5"/><nd ref="6"/><tag k="highway" v="footway"/></way>
      <way><nd ref="1"/><nd ref="4"/><tag k="railway" v="rail"/></way>
    </osm>"""
    path.write_bytes(gzip.compress(xml))
    graph, snaps, barriers = read_map(path, lambda lat, lon: (lat, lon))
    paths = route(graph, 1, [4, 5])
    assert paths[4] == 100
    assert 5 not in paths
    assert snaps.nearest((0, 20))[1] == 0
    assert barriers["rail"].nearest((0, 0)) == (True, 0)


def test_live_allowance_can_change_a_verdict_inside_the_cutoff():
    assert advice(walk_seconds(400), 600) == "go"
    assert advice(540, 600) == "missed"


def test_cutoff_is_inclusive_and_missing_routes_are_unknown():
    rows = [
        dict(group="rail", point=0, stop="a", status="ok", estimate_s=600, street_s=601, ratio=1.002),
        dict(group="rail", point=0, stop="b", status="ok", estimate_s=601, street_s=600, ratio=0.998),
        dict(group="rail", point=1, stop="a", status="ok", estimate_s=374, street_s=540, ratio=1.44),
        dict(group="rail", point=2, stop="c", status="no_path_within_limit", estimate_s=300),
    ]
    stats = summarize(rows)
    assert stats["origins"] == 3
    assert stats["routed_origins"] == 2
    assert stats["currently_within"] == 2
    assert stats["move_in"] == stats["move_out"] == 1
    assert stats["both_within"] == stats["flips_both"]["600"] == 1
    assert stats["median_of_origin_medians"] == 1.22
    assert summarize(rows[-1:])["street_over_estimate"] == {}
