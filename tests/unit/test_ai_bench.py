import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from secondbrain.modules.ai import bench
from secondbrain.modules.ai.ollama import OllamaClient, OllamaUnavailable
from secondbrain.modules.ai.schema import Extraction

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "ai_bench_example.jsonl"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone(timedelta(hours=1)))


def case(**expect):
    return bench.Case("c1", "en", NOW, "text", {"intent": "new_event", **expect})


def ext(**kw):
    return Extraction.model_validate({"intent": "new_event", **kw})


def test_parse_example_fixture():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    assert [c.id for c in cases] == ["e01", "e02", "e03"]


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        '{"id": "a"}',
        '{"id": "a", "now": "2026-12-10T12:00:00", "text": "t", "expect": {"intent": "other"}}',
        '{"id": "a", "now": "2026-12-10T12:00:00+01:00", "text": "t", "expect": {}}',
    ],
)
def test_bad_test_set_error_has_no_line_content(line):
    with pytest.raises(bench.BenchInputError) as err:
        bench.parse_cases(line)
    assert "line 1" in str(err.value) and "not json" not in str(err.value)


def test_duplicate_ids_and_empty_set_rejected():
    ok = json.dumps(
        {"id": "a", "now": "2026-12-10T12:00:00+01:00", "text": "t", "expect": {"intent": "other"}}
    )
    with pytest.raises(bench.BenchInputError):
        bench.parse_cases(ok + "\n" + ok)
    with pytest.raises(bench.BenchInputError):
        bench.parse_cases("\n")


def test_scoring_per_field():
    c = case(
        title_any=["Zahn", "dentist"],
        start="2026-12-15T09:30",
        end="2026-12-15T10:30",
        location_any=["praxis"],
        prep_any=["karte", "röntgen"],
    )
    good = ext(
        title="Beim ZAHNarzt",
        location="Praxis Nord",
        prep_items=["Versicherungskarte", "Röntgenbilder"],
        when={"weekday": "tue", "time": "09:30"},
    )
    assert bench.score(good, c) == dict.fromkeys(bench.FIELDS, True)
    bad = ext(title="Arzt", prep_items=["Karte"], when={"weekday": "tue", "time": "09:00"})
    s = bench.score(bad, c)
    assert s["intent"] and not (s["title"] or s["start"] or s["end"] or s["location"] or s["prep"])


def test_optional_fields_are_skipped_and_null_start_means_no_date():
    assert bench.score(ext(), case()) == {"intent": True}
    c = case(start=None)
    assert bench.score(ext(), c)["start"] is True
    assert bench.score(ext(when={"day_offset": 1}), c)["start"] is False


def test_all_day_start_format():
    c = case(start="2026-12-15")
    assert bench.score(ext(when={"day": 15, "month": 12}), c)["start"] is True


def test_wrong_intent():
    assert bench.score(ext(), bench.Case("c", "en", NOW, "t", {"intent": "question"})) == {
        "intent": False
    }


def test_failed_score_marks_scored_fields_wrong():
    c = case(title_any=["x"], start=None)
    assert bench.failed_score(c) == {"intent": False, "title": False, "start": False}


# --- runner against a fake Ollama ---

SENT_TEXTS = {
    "Zahnarzt am 14. Januar um 9:30, Versicherungskarte mitbringen": {
        "intent": "new_event",
        "title": "Zahnarzt",
        "prep_items": ["Versicherungskarte"],
        "when": {"day": 14, "month": 1, "time": "09:30"},
    },
    "Зустріч з вчителем наступного вівторка о 16:00 у школі": {
        "intent": "new_event",
        "title": "Зустріч з вчителем",
        "location": "школа",
        "when": {"weekday": "tue", "time": "16:00"},
    },
    "Remember to buy bread": {"intent": "new_event", "title": "Bread"},  # wrong intent
}


def fake_ollama(bad_models=(), missing=()):
    calls = {"unload": []}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "good", "size": 3 * 2**30}]})
        body = json.loads(req.content)
        if body["model"] in missing:
            return httpx.Response(404, json={"error": "nope"})
        if req.url.path == "/api/generate":
            calls["unload"].append(body["model"])
            return httpx.Response(200, json={})
        text = body["messages"][-1]["content"]
        if body["model"] in bad_models:
            return httpx.Response(200, json={"message": {"content": "garbage"}})
        out = SENT_TEXTS[text]
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps(out)},
                "prompt_eval_count": 1500,
                "eval_count": 9,
            },
        )

    client = OllamaClient("http://x", timeout=5, transport=httpx.MockTransport(handler))
    return client, calls


def test_run_and_report_end_to_end_without_text_or_output():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    client, calls = fake_ollama(bad_models={"bad"})
    reports = bench.run_bench(client, cases, ["good", "bad"], progress=io.StringIO())
    good, bad = reports
    assert [r.correct for r in good.runs] == [True, True, False]
    assert good.memory_bytes == 3 * 2**30 and good.load_seconds is not None
    assert [r.status for r in bad.runs] == ["invalid"] * 3
    assert any("format ignored" in n for n in bad.notes)
    assert calls["unload"] == ["good", "bad"]

    text = bench.render_report(reports, len(cases), 1)
    assert "drafts correct: 2/3" in text and "drafts correct: 0/3" in text
    assert "valid first try: 100%" in text and "3.0 GiB" in text
    assert "max prompt tokens seen: 1500" in text
    assert "noise" in text and "e03" in text
    for secret in [*SENT_TEXTS, "Zahnarzt", "garbage", "Versicherungskarte"]:
        assert secret not in text


def test_repeat_multiplies_runs():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    client, _ = fake_ollama()
    (rep,) = bench.run_bench(client, cases, ["good"], repeat=2)
    assert len(rep.runs) == 6
    assert "drafts correct: 4/6" in bench.render_report([rep], 3, 2)


def test_timeout_counts_invalid_and_continues():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    state = {"n": 0}

    def handler(req):
        if req.url.path != "/api/chat":
            return httpx.Response(200, json={"models": []})
        state["n"] += 1
        if state["n"] == 2:  # first scored call
            raise httpx.ReadTimeout("t", request=req)
        text = json.loads(req.content)["messages"][-1]["content"]
        return httpx.Response(200, json={"message": {"content": json.dumps(SENT_TEXTS[text])}})

    client = OllamaClient("http://x", transport=httpx.MockTransport(handler))
    (rep,) = bench.run_bench(client, cases, ["m"])
    assert [r.status for r in rep.runs] == ["timeout", "ok", "ok"]
    assert "timeouts: 1" in bench.render_report([rep], 3, 1)


def test_server_error_mid_run_keeps_the_report():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    state = {"n": 0}

    def handler(req):
        if req.url.path != "/api/chat":
            return httpx.Response(200, json={"models": []})
        state["n"] += 1
        if state["n"] == 3:
            return httpx.Response(500, json={})
        text = json.loads(req.content)["messages"][-1]["content"]
        return httpx.Response(200, json={"message": {"content": json.dumps(SENT_TEXTS[text])}})

    client = OllamaClient("http://x", transport=httpx.MockTransport(handler))
    (rep,) = bench.run_bench(client, cases, ["m"])
    assert [r.status for r in rep.runs] == ["ok", "error", "ok"]
    assert any("server error" in n for n in rep.notes)


def test_unreachable_first_model_aborts_but_later_missing_model_is_skipped():
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    client, _ = fake_ollama(missing={"gone"})
    with pytest.raises(OllamaUnavailable):
        bench.run_bench(client, cases, ["gone", "good"])
    client, _ = fake_ollama(missing={"gone"})
    good, gone = bench.run_bench(client, cases, ["good", "gone"])
    assert good.runs and not gone.runs and "skipped" in gone.notes[0]


def test_percentiles_and_failures_listing():
    assert bench._p90([1.0]) == 1.0
    assert bench._p90([float(i) for i in range(1, 11)]) == 9.0
    cases = bench.parse_cases(FIXTURE.read_text(encoding="utf-8"))
    client, _ = fake_ollama(bad_models={"bad"})
    with_f = bench.run_bench(client, cases, ["bad"], show_failures=True)
    # invalid answers carry no model output any more (T-020); only wrong-but-valid ones are shown
    assert "garbage" not in bench.render_failures(with_f)
    assert "PRIVATE" in bench.render_failures(with_f)
    client, _ = fake_ollama(bad_models={"bad"})
    without = bench.run_bench(client, cases, ["bad"])
    assert "garbage" not in bench.render_failures(without)
