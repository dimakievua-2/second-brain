import io
import json
from pathlib import Path

import httpx
import pytest

from secondbrain import cli
from secondbrain.modules.ai.ollama import OllamaClient

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "ai_bench_example.jsonl"


def client(handler):
    return OllamaClient("http://x", timeout=5, transport=httpx.MockTransport(handler))


def ok_handler(req):
    if req.url.path == "/api/chat":
        return httpx.Response(200, json={"message": {"content": json.dumps({"intent": "other"})}})
    return httpx.Response(200, json={"models": []})


def test_runs_and_exits_zero_even_with_bad_scores(capsys):
    code = cli.main(
        ["ai-bench", "--models", "m1"],
        ai_client=client(ok_handler),
        stdin=io.StringIO(FIXTURE.read_text(encoding="utf-8")),
    )
    out = capsys.readouterr()
    assert code == 0
    assert "== m1" in out.out and "drafts correct" in out.out
    assert "Zahnarzt" not in out.out


def test_show_failures_goes_to_stderr_only(capsys):
    cli.main(
        ["ai-bench", "--models", "m1", "--show-failures"],
        ai_client=client(ok_handler),
        stdin=io.StringIO(FIXTURE.read_text(encoding="utf-8")),
    )
    out = capsys.readouterr()
    assert "PRIVATE" in out.err and "PRIVATE" not in out.out


def test_connection_error_exits_two(capsys):
    def down(req):
        raise httpx.ConnectError("refused", request=req)

    code = cli.main(
        ["ai-bench", "--models", "m1"],
        ai_client=client(down),
        stdin=io.StringIO(FIXTURE.read_text(encoding="utf-8")),
    )
    assert code == 2
    assert "ollama not usable" in capsys.readouterr().err


def test_bad_test_set_exits_two(capsys):
    code = cli.main(
        ["ai-bench", "--models", "m1"], ai_client=client(ok_handler), stdin=io.StringIO("nope")
    )
    assert code == 2
    assert "test set rejected" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [["ai-bench"], ["ai-bench", "--models", ","], ["ai-bench", "--models", "a", "--repeat", "0"]],
)
def test_usage_errors(argv):
    with pytest.raises(SystemExit) as err:
        cli.main(argv, ai_client=client(ok_handler), stdin=io.StringIO(""))
    assert err.value.code == 2
