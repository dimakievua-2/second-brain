"""Local model benchmark: scoring, runner and report.

Test set format (JSON Lines on stdin, one message per line; the real set is private and never
committed, see tests/fixtures/ai_bench_example.jsonl for invented lines):

    {"id": "m01", "lang": "de", "now": "2026-12-10T12:00:00+01:00", "text": "...", "expect": {...}}

`now` is timezone-aware. `expect` keys:
    intent       required: new_event | question | correction | confirmation | other
    title_any    list of keywords; one must appear in the title (case-insensitive)
    start        "YYYY-MM-DDTHH:MM" local, "YYYY-MM-DD" for all-day, null = no usable date
    end          optional, same formats
    location_any optional list of keywords, one must appear in the location
    prep_any     optional list; each entry must appear in some prep item
Only keys present in `expect` are scored. A draft is correct if every scored field is right.

The report holds ids and numbers only: never message text or model output.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, TextIO

from secondbrain.modules.ai.ollama import (
    ExtractionFailed,
    OllamaClient,
    OllamaError,
    OllamaTimeout,
    OllamaUnavailable,
)
from secondbrain.modules.ai.prompt import build_messages
from secondbrain.modules.ai.schema import Extraction
from secondbrain.modules.ai.when import NeedsQuestion, resolve

FIELDS = ("intent", "title", "start", "end", "location", "prep")
WARMUP_TIMEOUT_FACTOR = 3
NOISE_NOTE = (
    "Note: with about 20 messages, a difference of one or two correct drafts "
    "between models is noise."
)


class BenchInputError(ValueError):
    """Bad test set. The message has a line number only, never the line."""


@dataclass(frozen=True)
class Case:
    id: str
    lang: str
    now: datetime
    text: str
    expect: dict[str, Any]


def parse_cases(source: str) -> list[Case]:
    cases: list[Case] = []
    seen: set[str] = set()
    for number, line in enumerate(source.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            case = Case(
                id=str(raw["id"]),
                lang=str(raw.get("lang", "")),
                now=datetime.fromisoformat(raw["now"]),
                text=str(raw["text"]),
                expect=dict(raw["expect"]),
            )
        except (ValueError, KeyError, TypeError):
            raise BenchInputError(f"line {number}: not a valid test case") from None
        if case.now.tzinfo is None:
            raise BenchInputError(f"line {number}: 'now' needs a UTC offset")
        if "intent" not in case.expect:
            raise BenchInputError(f"line {number}: expect.intent is required")
        if case.id in seen:
            raise BenchInputError(f"line {number}: duplicate id")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise BenchInputError("no test cases")
    return cases


def _fmt(value: datetime | date) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M")
    return value.isoformat()


def _resolved(extraction: Extraction, case: Case) -> tuple[str | None, str | None]:
    result = resolve(extraction.when, case.now, duration_min=extraction.duration_min)
    if isinstance(result, NeedsQuestion):
        return None, None
    return _fmt(result.local_start), _fmt(result.local_end)


def _any_keyword(keywords: Any, value: str | None) -> bool:
    haystack = (value or "").casefold()
    return any(str(k).casefold() in haystack for k in keywords)


def score(extraction: Extraction, case: Case) -> dict[str, bool]:
    """Correct/incorrect per scored field (only the fields present in `expect`)."""
    expect = case.expect
    out = {"intent": extraction.intent.value == expect["intent"]}
    if "title_any" in expect:
        out["title"] = _any_keyword(expect["title_any"], extraction.title)
    if "start" in expect or "end" in expect:
        start, end = _resolved(extraction, case)
        if "start" in expect:
            out["start"] = start == expect["start"]
        if "end" in expect:
            out["end"] = end == expect["end"]
    if "location_any" in expect:
        out["location"] = _any_keyword(expect["location_any"], extraction.location)
    if "prep_any" in expect:
        items = [p.casefold() for p in extraction.prep_items]
        out["prep"] = all(
            any(str(k).casefold() in item for item in items) for k in expect["prep_any"]
        )
    return out


def failed_score(case: Case) -> dict[str, bool]:
    """Invalid output: every field that would have been scored is wrong."""
    keys = {"intent"}
    for expect_key, name in (
        ("title_any", "title"),
        ("start", "start"),
        ("end", "end"),
        ("location_any", "location"),
        ("prep_any", "prep"),
    ):
        if expect_key in case.expect:
            keys.add(name)
    return {k: False for k in keys}


@dataclass
class MessageRun:
    case_id: str
    status: (
        str  # "ok" (valid first try), "retry" (valid after retry), "invalid", "timeout", "error"
    )
    fields: dict[str, bool]
    seconds: float
    prompt_tokens: int = 0
    failure: str | None = None  # private: only kept with show_failures

    @property
    def correct(self) -> bool:
        return all(self.fields.values())


@dataclass
class ModelReport:
    model: str
    runs: list[MessageRun] = field(default_factory=list)
    load_seconds: float | None = None
    memory_bytes: int | None = None
    notes: list[str] = field(default_factory=list)


def run_bench(
    client: OllamaClient,
    cases: list[Case],
    models: list[str],
    *,
    repeat: int = 1,
    show_failures: bool = False,
    progress: TextIO | None = None,
) -> list[ModelReport]:
    """Run each model in turn; unload it afterwards. `OllamaUnavailable` on the very first
    warm-up call aborts (nothing reachable); later it only marks that model as skipped."""
    reports: list[ModelReport] = []
    for model in models:
        report = ModelReport(model)
        reports.append(report)
        if progress:
            print(f"model {model}: warm-up ...", file=progress, flush=True)
        warm = build_messages(cases[0].text, cases[0].now)
        try:
            result = client.chat_extract(
                model, warm, timeout=client.timeout * WARMUP_TIMEOUT_FACTOR
            )
            report.load_seconds = result.seconds
            if not result.first_try_valid:
                report.notes.append(
                    "format ignored? the warm-up reply was not schema-valid first try"
                )
        except ExtractionFailed:
            report.notes.append("format ignored? the warm-up reply was never schema-valid")
        except OllamaTimeout:
            report.notes.append("warm-up timed out; the load time is unknown")
        except OllamaUnavailable:
            if len(reports) == 1:
                raise
            report.notes.append("model unavailable (pull or load failed); skipped")
            continue
        for run_no in range(repeat):
            for index, case in enumerate(cases, start=1):
                if progress:
                    print(
                        f"model {model}: run {run_no + 1}/{repeat}, message {index}/{len(cases)}",
                        file=progress,
                        flush=True,
                    )
                report.runs.append(_one(client, model, case, show_failures))
        try:
            loaded = client.ps()
            report.memory_bytes = loaded.get(model) or (
                next(iter(loaded.values())) if len(loaded) == 1 else None
            )
        except OllamaError:
            report.notes.append("could not read the memory size")
        try:
            client.unload(model)
        except OllamaError:
            report.notes.append("could not unload the model")
        errors = sum(r.status == "error" for r in report.runs)
        if errors:
            report.notes.append(f"{errors} call(s) failed with a server error (counted wrong)")
    return reports


def _one(client: OllamaClient, model: str, case: Case, keep_failure: bool) -> MessageRun:
    messages = build_messages(case.text, case.now)
    try:
        res = client.chat_extract(model, messages)
    except OllamaTimeout:
        return MessageRun(case.id, "timeout", failed_score(case), client.timeout)
    except OllamaUnavailable:
        return MessageRun(case.id, "error", failed_score(case), 0.0)
    except ExtractionFailed as exc:
        return MessageRun(
            case.id, "invalid", failed_score(case), 0.0, failure=exc.raw if keep_failure else None
        )
    fields = score(res.extraction, case)
    run = MessageRun(
        case.id, "ok" if res.first_try_valid else "retry", fields, res.seconds, res.prompt_tokens
    )
    if keep_failure and not run.correct:
        run.failure = res.extraction.model_dump_json(exclude_defaults=True)
    return run


def _p90(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(math.ceil(0.9 * len(ordered)) - 1, 0)]


def render_report(reports: list[ModelReport], n_cases: int, repeat: int) -> str:
    lines = [f"Benchmark: {n_cases} messages x {repeat} run(s) per model", ""]
    for rep in reports:
        lines.append(f"== {rep.model}")
        for note in rep.notes:
            lines.append(f"  ! {note}")
        runs = rep.runs
        if not runs:
            lines.append("  no scored runs")
            lines.append("")
            continue
        total = len(runs)
        correct = sum(r.correct for r in runs)
        first = sum(r.status == "ok" for r in runs)
        valid = sum(r.status in ("ok", "retry") for r in runs)
        lines.append(f"  drafts correct: {correct}/{total}")
        lines.append(
            f"  valid first try: {100 * first / total:.0f}%"
            f"   valid after retry: {100 * valid / total:.0f}%"
        )
        timed = [r.seconds for r in runs if r.status in ("ok", "retry")]
        timeouts = sum(r.status == "timeout" for r in runs)
        if timed:
            lines.append(
                f"  seconds per message: median {statistics.median(timed):.1f},"
                f" p90 {_p90(timed):.1f}"
                f"   timeouts: {timeouts}"
            )
        else:
            lines.append(f"  seconds per message: n/a   timeouts: {timeouts}")
        load = "n/a" if rep.load_seconds is None else f"{rep.load_seconds:.1f}s"
        mem = "n/a" if rep.memory_bytes is None else f"{rep.memory_bytes / 2**30:.1f} GiB"
        peak = max((r.prompt_tokens for r in runs), default=0)
        lines.append(f"  load time (warm-up call): {load}   memory (/api/ps): {mem}")
        lines.append(f"  max prompt tokens seen: {peak} (num_ctx headroom check)")
        lines.append("  per-field accuracy:")
        for name in FIELDS:
            scored = [r.fields[name] for r in runs if name in r.fields]
            if scored:
                lines.append(f"    {name:<9} {sum(scored)}/{len(scored)}")
        lines.append("")

    lines.append("Per-message grid (ok = all runs right, x = a run wrong, . = not scored)")
    for rep in reports:
        if not rep.runs:
            continue
        lines.append(f"== {rep.model}")
        lines.append("  id        " + " ".join(f"{n[:5]:<5}" for n in FIELDS) + " draft")
        by_id: dict[str, list[MessageRun]] = {}
        for r in rep.runs:
            by_id.setdefault(r.case_id, []).append(r)
        for case_id, group in by_id.items():
            cells = []
            for name in FIELDS:
                values = [r.fields[name] for r in group if name in r.fields]
                cells.append("." if not values else ("ok" if all(values) else "x"))
            draft = "ok" if all(r.correct for r in group) else "x"
            lines.append(f"  {case_id:<9} " + " ".join(f"{c:<5}" for c in cells) + f" {draft}")
        lines.append("")
    lines.append(NOISE_NOTE)
    return "\n".join(lines)


def render_failures(reports: list[ModelReport]) -> str:
    lines = ["PRIVATE, DON'T PASTE: model output of failed items"]
    for rep in reports:
        for r in rep.runs:
            if not r.correct and r.failure is not None:
                lines.append(f"{rep.model} {r.case_id} {r.status}: {r.failure}")
    return "\n".join(lines)
