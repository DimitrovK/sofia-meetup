"""PNG charts from results/*.json[l] into charts/ (2x resolution).

uv run --with matplotlib python -m lab.charts
"""
from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import matplotlib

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


def main() -> None:
    OUT.mkdir(exist_ok=True)
    made = [fairness_hist(), fairness_bands(), fairness_scatter()]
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
    for p in made:
        print(p)


if __name__ == "__main__":
    sys.exit(main())
