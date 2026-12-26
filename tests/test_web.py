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
