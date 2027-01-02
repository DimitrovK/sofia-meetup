"""Count overtakes in live delays: patterns before vs after the delayed re-split. Usage: lab.overtake_count ROUNDS GAP_S"""
import asyncio, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo

from meetup import build, raptor
from meetup.live import LiveFeed
import numpy as np

async def main(rounds, gap):
    today = datetime.now(ZoneInfo('Europe/Sofia')).date()
    t0 = time.time(); tt = build.build_for(today); print('built', today, round(time.time()-t0,1), 's', len(tt.patterns), 'patterns', len(tt.trip_ids), 'trips')
    live = LiveFeed(tt)
    for r in range(rounds):
        await live.refresh()
        d = live.delays_fn
        t0 = time.time(); pats = raptor._delayed_patterns(tt, d); ms = (time.time()-t0)*1000
        # patterns that split, trips moved out of their original group
        split = 0; moved = 0; routes = set()
        from collections import Counter
        orig = Counter(); new = Counter()
        for p in tt.patterns: orig[(p.route_id, tuple(p.stops))] += 1
        for p in pats: new[(p.route_id, tuple(p.stops))] += 1
        # a base pattern with n_trips that produced k groups: moved trips = sum(group sizes) - largest
        groups = {}
        for p in pats: groups.setdefault((p.route_id, tuple(p.stops)), []).append(len(p.trips))
        base_groups = {}
        for p in tt.patterns: base_groups.setdefault((p.route_id, tuple(p.stops)), []).append(len(p.trips))
        extra = sum(len(groups[k]) - len(base_groups[k]) for k in base_groups)
        split_keys = [k for k in base_groups if len(groups[k]) > len(base_groups[k])]
        routes = {tt.routes[k[0]].short_name if k[0] in tt.routes else k[0] for k in split_keys}
        print(datetime.now(ZoneInfo('Europe/Sofia')).strftime('%H:%M:%S'), 'trips with updates', len(d), 'delayed copy', round(ms), 'ms',
              'patterns', len(tt.patterns), '->', len(pats), f'(+{extra})', 'split pattern keys', len(split_keys), 'routes', sorted(routes)[:15], flush=True)
        if r < rounds-1: await asyncio.sleep(gap)
    await live.aclose()

asyncio.run(main(int(sys.argv[1]), float(sys.argv[2])))
