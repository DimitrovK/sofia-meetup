"""PNG charts from results/*.json[l] into charts/ (2x resolution).

uv run --with matplotlib python -m lab.charts
"""
from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import matplotlib
import matplotlib.ticker

from lab.common import pctl
from lab.live_coverage import usable_polls

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

S1, S2, S3 = "#257de0", "#f47230", "#00b894"
TEXT, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
DPI = 200
RES, OUT = Path("results"), Path("charts")


def style(ax, xlabel: str, ylabel: str, title: str, subtitle: str | None = None, sub_wrap: int = 105) -> None:
    ax.set_xlabel(xlabel, color=MUTED)
    ax.set_ylabel(ylabel, color=MUTED)
    t = textwrap.fill(title, 58)
    sub = textwrap.fill(subtitle, sub_wrap) if subtitle else ""
    n_t, n_s = t.count("\n") + 1, (sub.count("\n") + 1) if sub else 0
    ax.set_title(t, loc="left", color=TEXT, fontsize=13, fontweight="bold", pad=8 + 11 * n_s)
    if sub:
        ax.text(0, 1.015, sub, transform=ax.transAxes, color=MUTED, fontsize=8.5, va="bottom")
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s_ in ("top", "right"):
        ax.spines[s_].set_visible(False)
    for s_ in ("left", "bottom"):
        ax.spines[s_].set_color(GRID)
    ax.tick_params(colors=MUTED)


def read_jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def fairness_hist() -> Path:
    rs = [r for r in read_jsonl(RES / "fairness.jsonl") if r.get("best_gain_min") is not None]
    gain = [r["best_gain_min"] for r in rs]
    summ = json.loads((RES / "fairness-summary.json").read_text())["overall"]["best"]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.hist(gain, bins=range(0, int(max(gain)) + 3, 2), color=S1, edgecolor="white", linewidth=0.6)
    med = summ["gain_min_median"]
    ax.axvline(med, color=TEXT, linewidth=1, linestyle="--")
    ax.text(med + 0.5, ax.get_ylim()[1] * 0.92, f"median {med:.1f} min", color=TEXT, fontsize=9)
    style(ax, "Longer of the two trips is shorter by (min), vs the best simple rule",
          "Origin pair x departure (count)",
          "Fairest meeting place vs the best of three simple rules",
          f"{len(gain)} records from 500 random pairs at 08:00 and 18:00 (not independent); rules: metro near midpoint, "
          "best stop within 500 m, Serdica")
    fig.tight_layout()
    p = OUT / "fairness-gain-hist.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def fairness_bands() -> Path:
    summ = json.loads((RES / "fairness-summary.json").read_text())["by_distance_band"]
    bands = list(summ)
    rules = [("metro", "metro station near midpoint", S1), ("near", "best stop within 500 m of midpoint", S2),
             ("serdica", "always Serdica", S3)]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    w = 0.26
    for i, (k, label, col) in enumerate(rules):
        ys = [summ[b][k]["gain_min_median"] or 0 for b in bands]
        bars = ax.bar([x + (i - 1) * w for x in range(len(bands))], ys, w, color=col, label=label)
        for bar, v in zip(bars, ys):
            ax.text(bar.get_x() + bar.get_width() / 2, v, f"{v:.1f}", ha="center", va="bottom", color=TEXT, fontsize=8)
    ax.set_xticks(range(len(bands)), [f"{b}\n(n={summ[b]['n']})" for b in bands])
    style(ax, "Straight-line distance between the two origins", "Median: longer trip shorter by (min)",
          "Gain from the fairest place, by distance between the origins",
          "Median per distance band; random served points in the metro bbox + 3 km, not trip-weighted. Few records under 2 km")
    ax.legend(frameon=False, labelcolor=TEXT, fontsize=8, loc="upper right")
    fig.tight_layout()
    p = OUT / "fairness-gain-by-distance.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def fairness_scatter() -> Path:
    rs = [r for r in read_jsonl(RES / "fairness.jsonl") if r.get("has_suggestion")]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.scatter([r["origin_dist_m"] / 1000 for r in rs], [r["fair_worst_min"] for r in rs], s=9, alpha=0.5,
               color=S1, linewidths=0)
    style(ax, "Straight-line distance between the two origins (km)", "Longer of the two trips to the fairest place (min)",
          "The farther apart the origins, the longer the worst trip",
          f"{len(rs)} origin pair x departure combinations, depart 08:00 and 18:00 on 2027-01-05")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    fig.tight_layout()
    p = OUT / "fairness-distance-vs-worst.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def places_rules() -> Path:
    """Median gain of the fairest venue over each simple rule, Anywhere and Centre (p90 as a tick)."""
    summ = json.loads((RES / "fairness-places-summary.json").read_text())
    a, c = summ["anywhere"]["overall"], summ["centre"]
    rows = [("Best of the 3 rules below", a["best"], S1), ("Best venue <= 500 m of midpoint", a["near"], S1),
            ("Venue at metro nearest midpoint", a["metro"], S1), ("Venue nearest midpoint", a["midpoint"], S1),
            ("Venue next to Serdica", a["serdica"], S1),
            ("Centre: venue nearest centre", c["centre"], S2), ("Centre: random venue", c["random"], S2)]
    fig, ax = plt.subplots(figsize=(7.5, 4.4))
    ys = list(range(len(rows)))[::-1]
    for y, (label, g, col) in zip(ys, rows):
        ax.barh(y, g["gain_min_median"], 0.6, color=col)
        ax.plot([g["gain_min_p90"]] * 2, [y - 0.3, y + 0.3], color=TEXT, linewidth=1.2)
        ax.text(g["gain_min_p90"] + 0.4, y, f"median {g['gain_min_median']:.1f}, p90 {g['gain_min_p90']:.1f} (n={g['n']})", va="center",
                color=TEXT, fontsize=8)
    ax.set_yticks(ys, [r[0] for r in rows], fontsize=8)
    style(ax, "Longer of the two trips is shorter by (min): bar = median, tick = p90", "",
          "Fairest real venue vs simple ways to pick one",
          f"Blue: Anywhere ({summ['venues_any']} OSM venues). Orange: Centre, {summ['venues_in_centre_circle']} venues within "
          f"1.2 km of Serdica. {summ['pairs']} random pairs at 08:00 and 18:00 on {summ['service_date']} (not independent, "
          "not trip-weighted). Gains are >= 0 by construction", sub_wrap=72)
    ax.set_xlim(0, max(r[1]["gain_min_p90"] for r in rows) + 15)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    fig.tight_layout()
    p = OUT / "fairness-places-rules.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def places_centre_hist() -> Path:
    rs = [r for r in read_jsonl(RES / "fairness-places.jsonl") if r["variant"] == "centre" and r.get("has_suggestion")]
    near = [r["centre_gain_min"] for r in rs if r.get("centre_gain_min") is not None]
    rnd = [r["random_gain_min"] for r in rs if r.get("random_gain_min") is not None]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    bins = range(0, int(max(near + rnd)) + 2, 1)
    ax.hist(near, bins=bins, color=S1, edgecolor="white", linewidth=0.6, label=f"vs venue nearest the centre (n={len(near)})")
    ax.hist(rnd, bins=bins, histtype="step", color=S2, linewidth=LINE_W, label=f"vs a random venue in the circle (n={len(rnd)})")
    style(ax, "Longer of the two trips is shorter by (min)", "Origin pair x departure (count)",
          "Already agreed on the centre: does the venue matter?",
          "Venues within 1.2 km of Serdica; fairest venue in the circle vs two simple picks. Same 500 random pairs at "
          "08:00 and 18:00 (not independent, not trip-weighted)")
    ax.legend(frameon=False, labelcolor=TEXT, fontsize=8)
    fig.tight_layout()
    p = OUT / "fairness-places-centre-hist.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def places_ringmall() -> Path:
    rs = [r for r in read_jsonl(RES / "fairness-places.jsonl") if r["variant"] == "ringmall" and r.get("has_plan")]
    gap = [r["gap_leave_min"] for r in rs]
    med = pctl(gap, 50)
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.hist(gap, bins=range(0, int(max(gap)) + 6, 5), color=S3, edgecolor="white", linewidth=0.6)
    ax.axvline(med, color=TEXT, linewidth=1, linestyle="--")
    ax.text(med + 0.8, ax.get_ylim()[1] * 0.92, f"median {med:.1f} min", color=TEXT, fontsize=9)
    style(ax, "Minutes between the two people's leave times", "Origin pairs (count)",
          "Be at Ring Mall by 19:00: how far apart the two leave",
          f"Illustrative: {len(rs)} of 500 random pairs (not trip-weighted) with a plan, Tuesday 2027-01-05, "
          "latest departure that still makes 19:00")
    fig.tight_layout()
    p = OUT / "fairness-places-ringmall.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


def bench_bars() -> Path:
    loc = json.loads((RES / "bench-local.json").read_text())["no_deadline"]
    remote = json.loads((RES / "bench-remote.json").read_text())
    rem = remote["timed"]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    xs = [0, 1]
    w, gap = 0.16, 0.01  # thin bars with a surface gap between neighbours
    b1 = ax.bar([x - (w + gap) / 2 for x in xs], [loc["p50_ms"], rem["p50_ms"]], w, color=S1, label="p50")
    b2 = ax.bar([x + (w + gap) / 2 for x in xs], [loc["p90_ms"], rem["p90_ms"]], w, color=S2, label="p90")
    for b in (*b1, *b2):
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), f"{b.get_height():.0f}", ha="center", va="bottom",
                color=TEXT, fontsize=9)
    ax.set_xticks(xs, [f"Local, in-process\npick_meeting (n={loc['n']})",
                       f"Deployed app, via a room\n(n={rem['n']}, includes 1 s debounce)"])
    style(ax, "", "Latency (ms)", "Router latency: in process vs over the internet",
          f"Local: one thread, no deadline, 3 repeats pooled. Remote: raw time from the second origin to the first answer. "
          f"{_remote_counts(remote)['answered']} of {remote['rooms']} rooms answered, {remote['over_3s']} over 3 s, "
          f"max {rem['max_ms']:.0f} ms (after the watched-room fix)")
    ax.legend(frameon=False, labelcolor=TEXT)
    fig.tight_layout()
    p = OUT / "bench-local-vs-remote.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


ANSWERS = ("suggestions", "no_connection", "no_stop_nearby", "deadline_passed")
S4 = "#f2a600"  # categorical slot 4 (validated adjacent with slots 1-3)
LINE_W = 1.5  # ~2 px at dpi 200
MARK_S = 36  # scatter marker area in pt^2: ~8 px across at dpi 200


def _remote_counts(res: dict) -> dict:
    out = {"answered": 0, "suggestions": 0, "no_connection": 0, "failed": 0}
    for s_ in res["samples"]:
        if s_["outcome"] in ANSWERS:
            out["answered"] += 1
            out["suggestions" if s_["outcome"] == "suggestions" else "no_connection"] += 1
        else:
            out["failed"] += 1
    return out


def bench_before_after() -> Path:
    """Per-sample remote latency before and after the watched-room fix (caa564f), with answered counts."""
    before = json.loads((RES / "bench-remote-before-fix.json").read_text())
    after = json.loads((RES / "bench-remote.json").read_text())
    cb, ca = _remote_counts(before), _remote_counts(after)
    fail_y = 30_000
    fig, ax = plt.subplots(figsize=(7.5, 4.4))
    ax.set_yscale("log")
    ax.axhline(3000, color=MUTED, linewidth=1.5, linestyle=(0, (6, 4)), zorder=1)
    ax.text(1, 3150, "3 s", color=MUTED, fontsize=8, va="bottom")
    ax.axhline(fail_y, color=GRID, linewidth=0.8, zorder=0)
    for res, col, name, c in ((before, S2, "Before fix", cb), (after, S1, "After fix", ca)):
        smp = res["samples"]
        ok = [(i + 1, s_["ms"]) for i, s_ in enumerate(smp) if s_["outcome"] == "suggestions" and s_["ms"] is not None]
        nc = [(i + 1, s_["ms"]) for i, s_ in enumerate(smp) if s_["outcome"] in ANSWERS[1:] and s_["ms"] is not None]
        bad = [i + 1 for i, s_ in enumerate(smp) if s_["outcome"] not in ANSWERS]
        ax.scatter(*zip(*ok), s=MARK_S, color=col, edgecolors="white", linewidths=1, zorder=3,
                   label=f"{name}: {c['answered']} of {len(smp)} answered (p50 {res['timed']['p50_ms']:,.0f} ms, "
                         f"max {res['timed']['max_ms']:,.0f} ms)")
        if nc:
            ax.scatter(*zip(*nc), s=MARK_S, facecolors="white", edgecolors=col, linewidths=1.2, zorder=3,
                       label=f"{name}: no route within 2 h ({len(nc)}, a valid answer)")
        if bad:
            ax.scatter(bad, [fail_y] * len(bad), s=MARK_S, marker="x", color=col, linewidths=1.2, zorder=3,
                       label=f"{name}: no answer, HTTP 504 or timeout ({len(bad)})")
    ax.text(1, fail_y * 1.12, "no answer", color=MUTED, fontsize=8, va="bottom")
    ax.set_ylim(800, 45_000)
    ax.set_xlim(0, 105)
    ax.set_yticks([1000, 2000, 3000, 5000, 10000, 20000], ["1,000", "2,000", "3,000", "5,000", "10,000", "20,000"])
    ax.minorticks_off()
    style(ax, "Room number in the run (rooms created one after another, 1 s apart)",
          "Time to first answer (ms, log scale)",
          "Remote bench before and after recomputing only watched rooms",
          "100 rooms per run, deployed 1 vCPU app, holiday service 26 Dec 2026. Raw client time, 1 s server debounce "
          "included. Fix (caa564f): only watched rooms recompute, one compute at a time, queued rooms keep their place", sub_wrap=92)
    ax.legend(frameon=False, labelcolor=TEXT, fontsize=7.5, loc="center right", bbox_to_anchor=(1, 0.5))
    fig.tight_layout()
    p = OUT / "bench-remote-before-after.png"
    fig.savefig(p, dpi=DPI)
    plt.close(fig)
    return p


LIVE_COLS = {"tram": S1, "trolleybus": S2, "bus": S3, "metro": S4}


def live_runs(srcs: list[Path]) -> list[list[dict]]:
    """Usable polls per input file, in time order; missing or still-empty files are skipped."""
    runs = []
    for src in srcs:
        if src.exists():
            polls = usable_polls(read_jsonl(src))
            if polls:
                runs.append(polls)
    return sorted(runs, key=lambda r: r[0]["ts"])


def live_chart(srcs: list[Path], dest: Path, title: str, subtitle: str | None = None) -> Path | None:
    """Share of active trips with a live update, by mode, against Sofia local time.

    One panel per run (the gap between runs is cut out), all panels on the same y scale.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import matplotlib.dates as mdates
    tz = ZoneInfo("Europe/Sofia")
    runs = live_runs(srcs)
    if not runs:
        return None
    modes = [m for m in LIVE_COLS if any(m in r["modes"] for run in runs for r in run)]
    times = [[datetime.fromisoformat(r["ts"]).astimezone(tz) for r in run] for run in runs]
    durs = [max((t[-1] - t[0]).total_seconds(), 600) for t in times]
    widths = [max(d, 0.3 * max(durs)) for d in durs]  # a short run still gets a readable panel
    fig, axes = plt.subplots(1, len(runs), figsize=(7.5, 4.2), sharey=True, squeeze=False,
                             gridspec_kw={"width_ratios": widths, "wspace": 0.08})
    axes = axes[0]
    for k, (ax, run, xs) in enumerate(zip(axes, runs, times)):
        for m in modes:
            ys = [100 * r["modes"][m]["share_with_updates"]
                  if m in r["modes"] and r["modes"][m]["share_with_updates"] is not None else None for r in run]
            ax.plot(xs, ys, color=LIVE_COLS[m], linewidth=LINE_W, label=m if k == 0 else None,
                    marker="o" if len(run) < 3 else None, markersize=6, markeredgecolor="white")
        ax.set_ylim(-3, 103)
        dur = (xs[-1] - xs[0]).total_seconds()
        step = 5 if dur < 2400 else 15 if dur < 5400 else 30 if dur < 10800 else 60
        ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=list(range(0, 60, step)), tz=tz))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=tz))
        ax.margins(x=0.04)
        if k == 0:
            style(ax, "", "Active trips with a live update (%)", title, subtitle, sub_wrap=95)
        else:
            style(ax, "", "", "")
            ax.spines["left"].set_visible(False)
            ax.tick_params(axis="y", length=0)
        ax.text(0.02, 0.62, f"{xs[0]:%H:%M}-{xs[-1]:%H:%M}, {len(run)} polls", transform=ax.transAxes,
                color=MUTED, fontsize=8)
    if "metro" in modes:
        axes[-1].text(0.98, 0.04, "metro: no live data in the feed", transform=axes[-1].transAxes, ha="right",
                      color=TEXT, fontsize=8)
    fig.supxlabel("Sofia local time (gap between runs cut out)", color=MUTED, fontsize=10)
    axes[0].legend(frameon=False, labelcolor=TEXT, ncol=1, loc="center left", bbox_to_anchor=(0, 0.35), fontsize=8)
    fig.subplots_adjust(left=0.1, right=0.98, top=0.8, bottom=0.14)
    fig.savefig(dest, dpi=DPI)
    plt.close(fig)
    return dest


def _bars(ax, labels, series, fmt="{:.0%}"):
    """Grouped bars with a 2px gap and a value label on each (the orange fails 3:1 contrast on white)."""
    import numpy as np
    x = np.arange(len(labels))
    w = 0.38 if len(series) <= 2 else 0.8 / len(series) - 0.02
    for i, (name, vals, color) in enumerate(series):
        xs = x + (i - (len(series) - 1) / 2) * (w + 0.02)
        ax.bar(xs, vals, width=w, color=color, label=name)
        for xi, v in zip(xs, vals):
            ax.text(xi, v, fmt.format(v), ha="center", va="bottom", fontsize=8, color=TEXT)
    ax.set_xticks(x, labels)
    ax.yaxis.set_major_locator(matplotlib.ticker.MultipleLocator(0.05))
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    ax.legend(frameon=False, fontsize=9, loc="upper left")


def eta_early() -> Path:
    s = json.loads((RES / "eta-20261228-summary.json").read_text())["by"]
    labels = list(s["all"].keys())
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    _bars(ax, labels, [("07-10 and 16-19", [s["peak"][b]["left_earlier_60s"] for b in labels], S2),
                       ("rest of the day", [s["offpeak"][b]["left_earlier_60s"] for b in labels], S1)])
    style(ax, "How far ahead the prediction was made (min before the vehicle left)",
          "Predictions",
          "How often the vehicle left more than a minute before the predicted time",
          f"{s['all'][labels[0]]['n'] + sum(s['all'][b]['n'] for b in labels[1:]):,} live predictions matched to GPS "
          "departures, 1 in 8 Sofia surface stops, 2026-12-28 16:00 to 2026-12-29 10:20 (holiday week). "
          "Several predictions per departure, so not independent.")
    out = OUT / "eta-early-by-horizon.png"
    fig.tight_layout()
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    return out


def eta_allowance() -> Path:
    d = json.loads((RES / "eta-20261228-allowance.json").read_text())["by"]
    labels = list(d["none"]["all"].keys())
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    _bars(ax, labels, [("prediction as given", [d["none"]["all"][b]["gone_at_spare_60s"] for b in labels], S2),
                       ("with the allowance", [d["allowance"]["all"][b]["gone_at_spare_60s"] for b in labels], S1)],
          fmt="{:.1%}")
    style(ax, "How far ahead the prediction was made (min before the predicted time)",
          "Vehicle already gone",
          'Arriving with 1 minute to spare ("Leave now"): how often it has already left',
          "Same night of data. Allowance = min(150 s, 20% of the time until the predicted departure), chosen on "
          "this data, so in-sample.")
    out = OUT / "eta-allowance.png"
    fig.tight_layout()
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    return out


def schedule_gone() -> Path:
    g = json.loads((RES / "eta-20261228-schedule.json").read_text())["groups"]
    margins = ["0", "30", "60", "90", "120", "180"]
    labels = ["on time" if m == "0" else f"{int(m) // 60} min" if int(m) % 60 == 0 else f"{int(m) / 60:.1f} min"
              for m in margins]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    _bars(ax, labels, [("07-10 and 16-19", [g["peak"]["missed_if_at_stop"][m] for m in margins], S2),
                       ("rest of the day", [g["offpeak"]["missed_if_at_stop"][m] for m in margins], S1)],
          fmt="{:.1%}")
    ax.set_ylim(0, 0.3)
    ax.legend(frameon=False, fontsize=9, loc="upper right")
    style(ax, "How early you are at the stop, before the timetable time", "Vehicle already gone",
          "Following the timetable: how often the vehicle has already left",
          f"{g['all']['n']:,} GPS departures matched to the published timetable, 1 in 8 Sofia surface stops, "
          "2026-12-28 16:00 to 2026-12-29 10:10 (holiday week). Not the first stop of a trip.")
    out = OUT / "schedule-gone-by-margin.png"
    fig.tight_layout()
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    return out


def plan_margins() -> Path:
    d = json.loads((RES / "plan-margins.json").read_text())
    keys = [("missed_first_vehicle", "missed the first vehicle"), ("late_at_door", "reached the door after 19:00")]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    _bars(ax, [k[1] for k in keys], [("plan with no margins", [d["off"]["risk_all"][k] for k, _ in keys], S2),
                                     ("2 min at the stop, 3 min at the end", [d["on"]["risk_all"][k] for k, _ in keys], S1)],
          fmt="{:.1%}")
    ax.set_ylim(0, 0.32)
    ax.legend(frameon=False, fontsize=9, loc="upper center", ncols=2)
    style(ax, "", "People with a plan that rides",
          '"Be there at 19:00" at Ring Mall: estimated risk per person',
          f"{d['on']['risk_all']['riders']} people (500 random pairs, Tuesday timetable, plans from 17:00). Estimate: the "
          "measured timetable deviations applied to each plan's first and last vehicle; transfers not modelled; "
          "margins chosen on the same data.")
    out = OUT / "plan-margins-ringmall.png"
    fig.tight_layout()
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    return out


def assistant_eval() -> Path:
    d = json.loads((RES / "assistant-eval.json").read_text())
    ms = sorted(d["models"].items(), key=lambda kv: kv[1]["accuracy"]["all"])
    fig, ax = plt.subplots(figsize=(8.5, 3.9))
    ys = range(len(ms))
    ax.barh(list(ys), [v["accuracy"]["all"] for _, v in ms], color=[S1 if i == len(ms) - 1 else MUTED for i in ys], height=0.55)
    for y, (_, v) in zip(ys, ms):
        bi = v["by_intent"]
        ax.text(v["accuracy"]["all"] + 0.01, y, f"{v['accuracy']['all']:.1%}   meetup {bi['meetup']:.0%} / line {bi['line']:.0%} / "
                f"stop {bi['stop']:.0%} / unknown {bi['unknown']:.0%}", va="center", fontsize=8, color=TEXT)
    ax.set_yticks(list(ys), [m for m, _ in ms])
    ax.set_xlim(0, 1.0)
    ax.xaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0, decimals=0))
    style(ax, "Calls fully right", "", "Ask box: four models on 60 typed sentences",
          f"{d['cases']} sentences x {d['reps']} runs per model, temperature 0, strict JSON schema, no fallback. Right = intent and every "
          "field right and nothing extra filled in; the labels give the share per intent.", sub_wrap=78)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    out = OUT / "assistant-accuracy.png"
    fig.tight_layout()
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    return out


def main() -> None:
    OUT.mkdir(exist_ok=True)
    made = [fairness_hist(), fairness_bands(), fairness_scatter()]
    if (RES / "fairness-places-summary.json").exists():
        made += [places_rules(), places_centre_hist(), places_ringmall()]
    if (RES / "bench-local.json").exists() and (RES / "bench-remote.json").exists():
        made.append(bench_bars())
    if (RES / "bench-remote.json").exists() and (RES / "bench-remote-before-fix.json").exists():
        made.append(bench_before_after())
    # holiday: afternoon smoke + evening run (the evening file may still be growing; whatever is there is drawn)
    holiday = [RES / "live-smoke-20261226.jsonl", RES / "live-20261226-evening.jsonl"]
    p = live_chart(holiday, OUT / "live-holiday.png", "Holiday service, 26 Dec 2026",
                   "Share of active trips with a live GTFS-Realtime update, by mode; afternoon and evening runs, "
                   "one poll a minute straight from the public feed")
    if p:
        made.append(p)
    for src in sorted(RES.glob("live-2*.jsonl")):  # other runs (e.g. the weekday one): one chart each
        if src not in holiday and (p := live_chart([src], OUT / f"{src.stem}.png",
                                                  "Share of active trips with a live update, by mode")):
            made.append(p)
    if (RES / "eta-20261228-summary.json").exists() and (RES / "eta-20261228-allowance.json").exists():
        made += [eta_early(), eta_allowance()]
    if (RES / "eta-20261228-schedule.json").exists():
        made.append(schedule_gone())
    if (RES / "plan-margins.json").exists():
        made.append(plan_margins())
    if (RES / "assistant-eval.json").exists():
        made.append(assistant_eval())
    for p in made:
        print(p)


if __name__ == "__main__":
    sys.exit(main())
