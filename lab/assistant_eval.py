"""Four models on the same 60 typed sentences: does the parse come back right, how fast, and what does it cost.

uv run python -m lab.assistant_eval --estimate --models M1 M2 ... --reps 3     (no network, prints the $ estimate)
DO_INFERENCE_KEY=... uv run python -m lab.assistant_eval --models M1 M2 ... --reps 3 [--max-usd 1.0]
    -> results/assistant-eval-calls.jsonl (one row per call), results/assistant-eval.json (summary per model)

lab/assistant_cases.jsonl holds the sentences (synthetic, fixed "now" 2026-12-29 17:30, a Tuesday) and what the parse
should be. A call counts as right ("all") only when the intent and every field the case lists are right AND every other
field is null. Names (name/line/stop) are compared after meetup.places.normalize and may list several accepted
spellings; at and in_min exactly.
An errored call (timeout, 5xx after retries) counts as wrong, and is also counted in "errors".
Every finished call is appended to the calls file at once (a crash keeps what was paid for); `--summarise-only` rebuilds
the summary from that file. The pass stops itself when the real spend (from reported usage) passes --max-usd.
Each model gets its own client with no fallback, so its failures count against it. The prompt is the app's own.
Passes are interleaved (rep 0 of every model over all cases, then rep 1, ...), at most 4 calls in flight.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from lab.common import pctl
from meetup.assistant import RESPONSE_SCHEMA, Ask, build_messages, parse_reply
from meetup.inference import InferenceClient, ModelUnavailable
from meetup.places import normalize

CASES = Path(__file__).parent / "assistant_cases.jsonl"
OUT_CALLS = Path("results/assistant-eval-calls.jsonl")
OUT = Path("results/assistant-eval.json")
NOW = datetime(2026, 12, 29, 17, 30, tzinfo=ZoneInfo("Europe/Sofia"))  # a Tuesday
MODELS = ["openai-gpt-5.4-nano", "anthropic-claude-5.5-haiku", "deepseek-v4.1-flash", "mistral-3-14B"]
IN_FLIGHT = 4
RETRIES = 3

# USD per 1M tokens (input, output). Source: docs.digitalocean.com/products/inference/details/pricing/, page updated
# 2026-12-22. Haiku uses the page's higher tier; mistral-3-14B is listed as "Ministral 3 14B Instruct".
PRICES = {
    "openai-gpt-5.4-nano": (0.20, 1.25),
    "anthropic-claude-5.5-haiku": (0.50, 2.50),
    "deepseek-v4.1-flash": (0.30, 1.20),
    "mistral-3-14B": (0.20, 0.20),
}
# (prompt, completion) tokens measured on one real call with REF_TEXT; deepseek's 127 includes 82 reasoning tokens
TOKENS_PER_CALL = {
    "openai-gpt-5.4-nano": (758, 46),
    "anthropic-claude-5.5-haiku": (1584, 195),
    "deepseek-v4.1-flash": (666, 127),
    "mistral-3-14B": (650, 58),
}
REF_TEXT = "кафе в Лозенец в 19:00"
CHARS_PER_TOKEN = 3.0  # rough, for the difference in text length only

NAME_FIELDS = ("name", "line", "stop")
FIELDS = ("cat", "mode", "name", "at", "in_min", "line", "stop")


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def _same(field: str, want, got) -> bool:
    """name/line/stop: ``want`` may be a list of accepted spellings; compared after normalize."""
    if field in NAME_FIELDS:
        if not isinstance(got, str):
            return False
        wants = want if isinstance(want, list) else [want]
        return normalize(got) in {normalize(w) for w in wants}
    return want == got


def score(expect: dict, got: Ask) -> dict[str, bool]:
    """Per listed field (and "intent"): right or not. "all": intent and listed fields right, the rest null; an expected "unknown" is scored on intent alone."""
    out = {"intent": expect["intent"] == got.intent}
    if expect["intent"] == "unknown":  # the app ignores every field of an unknown reply: intent alone decides
        out["all"] = out["intent"]
        return out
    for f in FIELDS:
        if f in expect:
            out[f] = _same(f, expect[f], getattr(got, f))
    unlisted_null = all(getattr(got, f) is None for f in FIELDS if f not in expect)
    out["all"] = all(out.values()) and unlisted_null
    return out


def _usd(model: str, prompt: float, completion: float) -> float:
    pin, pout = PRICES[model]
    return (prompt * pin + completion * pout) / 1e6


def estimate(cases: list[dict], models: list[str], reps: int) -> dict:
    """Expected tokens and $ from the per-call table, the prompt scaled by each text's length against REF_TEXT."""
    per_model = {}
    for m in models:
        p0, c0 = TOKENS_PER_CALL[m]
        prompt = sum(max(p0 * 0.5, p0 + (len(c["text"]) - len(REF_TEXT)) / CHARS_PER_TOKEN) for c in cases) * reps
        completion = c0 * len(cases) * reps
        per_model[m] = {"calls": len(cases) * reps, "prompt_tokens": round(prompt), "completion_tokens": completion,
                        "usd": _usd(m, prompt, completion)}
    return {"models": per_model, "total_usd": sum(v["usd"] for v in per_model.values())}


def print_estimate(est: dict) -> None:
    for m, v in est["models"].items():
        print(f"{m:30s} {v['calls']:4d} calls  {v['prompt_tokens']:8d} in  {v['completion_tokens']:7d} out  ${v['usd']:.4f}")
    print(f"{'total':30s} ${est['total_usd']:.4f}")


class Spend:
    """Running $ from reported usage; sets ``stop`` once it passes ``limit``."""

    def __init__(self, limit: float | None, stop: asyncio.Event):
        self.limit, self.stop, self.usd = limit, stop, 0.0

    def add(self, model: str, usage: dict) -> None:
        self.usd += _usd(model, usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0)
        if self.limit is not None and self.usd > self.limit:
            self.stop.set()


async def _one(client: InferenceClient, model: str, case: dict, rep: int, sem: asyncio.Semaphore, stop: asyncio.Event,
               spend: Spend | None = None) -> dict | None:
    async with sem:
        if stop.is_set():
            return None
        row = {"model": model, "case": case["id"], "rep": rep, "intent": case["expect"]["intent"], "ms": None,
               "prompt_tokens": None, "completion_tokens": None, "ask": None, "score": None, "error": None}
        msgs = build_messages(case["text"], NOW)
        for attempt in range(RETRIES + 1):
            if stop.is_set():
                if attempt == 0:
                    return None
                row["error"] = "stopped"
                return row
            t0 = time.perf_counter()
            try:
                raw, _, usage = await client.complete(msgs, RESPONSE_SCHEMA)
            except ModelUnavailable as exc:
                row["ms"] = round((time.perf_counter() - t0) * 1000)
                why = str(exc)
                if "status 402" in why:  # balance used up: stop everything
                    stop.set()
                    row["error"] = why
                    return row
                if ("status 5" in why or "status 429" in why) and attempt < RETRIES:
                    await asyncio.sleep(2 ** attempt)  # 1, 2, 4 s
                    continue
                row["error"] = why
                return row
            row["ms"] = round((time.perf_counter() - t0) * 1000)
            if spend is not None:
                spend.add(model, usage)
            ask = parse_reply(raw)
            row["ask"] = {k: getattr(ask, k) for k in ("intent",) + FIELDS}
            row["score"] = score(case["expect"], ask)
            row["prompt_tokens"] = usage.get("prompt_tokens")
            row["completion_tokens"] = usage.get("completion_tokens")
            return row
        return row


async def _guarded(sink, client, model, case, rep, sem, stop, spend) -> None:
    try:
        row = await _one(client, model, case, rep, sem, stop, spend)
    except Exception as exc:  # one bad call must not take the pass down
        row = {"model": model, "case": case["id"], "rep": rep, "intent": case["expect"]["intent"], "ms": None,
               "prompt_tokens": None, "completion_tokens": None, "ask": None, "score": None,
               "error": f"harness: {type(exc).__name__}"}
    if row is not None:
        sink(row)


async def run(key: str, models: list[str], cases: list[dict], reps: int, timeout_s: float, sink,
              max_usd: float | None = None) -> tuple[bool, float]:
    """Run the pass, handing every finished row to ``sink`` at once. -> (stopped early, $ spent)."""
    clients = {m: InferenceClient(key, m, fallback=None, timeout_s=timeout_s) for m in models}
    sem, stop = asyncio.Semaphore(IN_FLIGHT), asyncio.Event()
    spend = Spend(max_usd, stop)
    try:
        order = [(m, c, r) for r in range(reps) for m in models for c in cases]  # rep-major: interleaved
        await asyncio.gather(*(_guarded(sink, clients[m], m, c, r, sem, stop, spend) for m, c, r in order))
    finally:
        for c in clients.values():
            await c.aclose()
    return stop.is_set(), spend.usd


def read_calls(path: Path | None = None) -> list[dict]:
    path = path or OUT_CALLS
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def rescore(calls: list[dict], cases: list[dict]) -> list[dict]:
    """Copies of the rows with the score recomputed from the stored reply and the current scoring rules."""
    expect = {c["id"]: c["expect"] for c in cases}
    out = []
    for c in calls:
        if c.get("ask") is not None and c["case"] in expect:
            c = {**c, "score": score(expect[c["case"]], Ask(**c["ask"]))}
        out.append(c)
    return out


def write_summary(calls: list[dict], est_usd: float | None, stopped: bool, timeout_s: float | None,
                  cases: list[dict] | None = None) -> dict:
    """The summary file, computed from the call rows alone (re-scored against ``cases`` when given)."""
    if cases is not None:
        calls = rescore(calls, cases)
    cases = len({c["case"] for c in calls})
    reps = (max(c["rep"] for c in calls) + 1) if calls else 0
    summary = {"now": NOW.isoformat(), "cases": cases, "reps": reps, "timeout_s": timeout_s,
               "estimate_usd": est_usd, "stopped_early": stopped, "models": summarise(calls)}
    summary["total_usd"] = sum(v["usd"] or 0 for v in summary["models"].values())
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return summary


def _mean(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def summarise(calls: list[dict]) -> dict:
    out = {}
    for m in dict.fromkeys(c["model"] for c in calls):
        rows = [c for c in calls if c["model"] == m]
        ok = [c for c in rows if c["score"] is not None]
        by_intent = {}
        for i in dict.fromkeys(c["intent"] for c in rows):
            rs = [c for c in rows if c["intent"] == i]
            by_intent[i] = sum(bool(c["score"] and c["score"]["all"]) for c in rs) / len(rs)
        by_field = {}
        for f in ("intent",) + FIELDS:
            vals = [c["score"][f] for c in ok if f in c["score"]]
            if vals:
                by_field[f] = sum(vals) / len(vals)
        ms = [c["ms"] for c in ok]
        pt, ct = _mean([c["prompt_tokens"] for c in ok]), _mean([c["completion_tokens"] for c in ok])
        usd = sum(_usd(m, c["prompt_tokens"] or 0, c["completion_tokens"] or 0) for c in rows) if m in PRICES else None
        out[m] = {"calls": len(rows), "errors": sum(c["error"] is not None for c in rows),
                  "accuracy": {"all": sum(bool(c["score"] and c["score"]["all"]) for c in rows) / len(rows)},
                  "by_intent": by_intent, "by_field": by_field,
                  "ms_p50": pctl(ms, 50), "ms_p90": pctl(ms, 90),
                  "tokens_mean": {"prompt": pt, "completion": ct}, "usd": usd}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", nargs="+", default=MODELS)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--estimate", action="store_true", help="print the $ estimate and exit (no network)")
    ap.add_argument("--max-usd", type=float, default=1.0, help="refuse a pass whose estimate is above this")
    ap.add_argument("--timeout", type=float, default=8.0, help="per-call seconds (8 = what the app uses)")
    ap.add_argument("--overwrite", action="store_true", help="replace an existing non-empty calls file")
    ap.add_argument("--summarise-only", action="store_true", help="rebuild the summary from the calls file, no calls")
    a = ap.parse_args(argv)
    if a.summarise_only:
        calls = read_calls()
        if not calls:
            print(f"{OUT_CALLS} is empty or missing", file=sys.stderr)
            return 2
        try:  # re-scoring is not a run: keep what the paid pass recorded
            prev = json.loads(OUT.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
        summary = write_summary(calls, prev.get("estimate_usd"), bool(prev.get("stopped_early")),
                                prev.get("timeout_s"), load_cases())
        print_summary(summary)
        return 0
    unknown = [m for m in a.models if m not in PRICES]
    if unknown:
        print(f"no price for: {', '.join(unknown)}", file=sys.stderr)
        return 2
    cases = load_cases()
    est = estimate(cases, a.models, a.reps)
    print_estimate(est)
    if a.estimate:
        return 0
    if est["total_usd"] > a.max_usd:
        print(f"estimate ${est['total_usd']:.2f} is above --max-usd {a.max_usd:.2f}; not running", file=sys.stderr)
        return 1
    key = os.environ.get("DO_INFERENCE_KEY", "").strip()
    if not key:
        print("DO_INFERENCE_KEY is not set", file=sys.stderr)
        return 2
    if OUT_CALLS.exists() and OUT_CALLS.stat().st_size > 0 and not a.overwrite:
        print(f"{OUT_CALLS} already has rows (a paid pass); pass --overwrite to replace it", file=sys.stderr)
        return 2
    OUT_CALLS.parent.mkdir(exist_ok=True)
    stopped, spent = False, 0.0
    with OUT_CALLS.open("w", encoding="utf-8") as f:  # truncated at the start; one flushed line per finished call
        def sink(row: dict) -> None:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()

        try:
            stopped, spent = asyncio.run(run(key, a.models, cases, a.reps, a.timeout, sink, a.max_usd))
        except KeyboardInterrupt:
            stopped = True
    calls = read_calls()
    summary = write_summary(calls, est["total_usd"], stopped, a.timeout, cases)
    print_summary(summary)
    return 3 if stopped else 0


def print_summary(summary: dict) -> None:
    for m, v in summary["models"].items():
        print(f"{m:30s} all {v['accuracy']['all']:.1%}  p50 {v['ms_p50']} ms  errors {v['errors']}  ${v['usd']:.4f}")
    print(f"spent ${summary['total_usd']:.4f}" + ("  (STOPPED EARLY: 402, interrupt or --max-usd; partial results written)"
                                                  if summary["stopped_early"] else ""))


if __name__ == "__main__":
    sys.exit(main())
