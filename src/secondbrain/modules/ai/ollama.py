"""Sync Ollama client. It returns data; it has no other side effects.

Logs hold the model name, duration, token counts and valid yes/no. Never the prompt, the message
or the model output, and no exception text (it may echo them): only class names.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import ValidationError

from secondbrain.modules.ai.schema import Extraction, extraction_json_schema

log = logging.getLogger(__name__)

SEED = 42


class OllamaError(RuntimeError):
    """Base class. Messages never contain prompt, text or model output."""


class OllamaUnavailable(OllamaError):
    """Cannot connect, or the server answered with an error status."""


class OllamaTimeout(OllamaError):
    pass


class ExtractionFailed(OllamaError):
    """No schema-valid answer after the retry. `raw` is the last output: private, never log it."""

    def __init__(self, raw: str = "") -> None:
        super().__init__("no valid extraction after retry")
        self.raw = raw


@dataclass(frozen=True)
class ChatResult:
    extraction: Extraction
    first_try_valid: bool
    seconds: float
    prompt_tokens: int
    eval_tokens: int


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 180.0,
        num_ctx: int = 4096,
        transport: httpx.BaseTransport | None = None,
        keep_alive: str | None = None,
    ) -> None:
        self._timeout = timeout
        self._num_ctx = num_ctx
        self._keep_alive = keep_alive  # None = not sent (Ollama's own default applies)
        self._http = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    @property
    def timeout(self) -> float:
        return self._timeout

    def close(self) -> None:
        self._http.close()

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float | None
    ) -> dict[str, Any]:
        try:
            resp = self._http.request(
                method, path, json=body, timeout=timeout if timeout is not None else self._timeout
            )
            resp.raise_for_status()
            data = resp.json()
        except httpx.TimeoutException as exc:
            raise OllamaTimeout("ollama call timed out") from exc
        except httpx.HTTPStatusError as exc:
            raise OllamaUnavailable(f"ollama answered HTTP {exc.response.status_code}") from None
        except (httpx.TransportError, ValueError) as exc:
            raise OllamaUnavailable(f"ollama unreachable ({type(exc).__name__})") from None
        if not isinstance(data, dict):
            raise OllamaUnavailable("unexpected ollama answer")
        return data

    def _chat(
        self, model: str, messages: list[dict[str, str]], timeout: float | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,
            "format": extraction_json_schema(),
            "options": {"temperature": 0, "num_ctx": self._num_ctx, "seed": SEED},
        }
        if self._keep_alive is not None:
            # Ollama takes a duration string ("30m") or a number of seconds (-1 = forever).
            body["keep_alive"] = (
                int(self._keep_alive) if self._keep_alive == "-1" else self._keep_alive
            )
        return self._request("POST", "/api/chat", body, timeout)

    def chat_extract(
        self, model: str, messages: list[dict[str, str]], *, timeout: float | None = None
    ) -> ChatResult:
        """One call, one retry with the validation error appended, then `ExtractionFailed`."""
        started = time.monotonic()
        prompt_tokens = eval_tokens = 0
        raw = ""
        first_try = True
        convo = list(messages)
        for attempt in (1, 2):
            data = self._chat(model, convo, timeout)
            prompt_tokens += int(data.get("prompt_eval_count") or 0)
            eval_tokens += int(data.get("eval_count") or 0)
            message = data.get("message")
            raw = str(message.get("content") or "") if isinstance(message, dict) else ""
            try:
                extraction = Extraction.model_validate_json(raw)
            except ValidationError as exc:
                first_try = False
                if attempt == 2:
                    break
                convo = [
                    *messages,
                    {"role": "assistant", "content": raw},
                    {
                        "role": "user",
                        "content": "The JSON was invalid: "
                        + "; ".join(
                            f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in exc.errors()
                        )
                        + ". Answer again with valid JSON only.",
                    },
                ]
                continue
            seconds = time.monotonic() - started
            log.info(
                "ollama_chat model=%s seconds=%.1f prompt_tokens=%d eval_tokens=%d"
                " valid=yes first_try=%s",
                model,
                seconds,
                prompt_tokens,
                eval_tokens,
                "yes" if first_try else "no",
            )
            return ChatResult(extraction, first_try, seconds, prompt_tokens, eval_tokens)
        log.info(
            "ollama_chat model=%s seconds=%.1f prompt_tokens=%d eval_tokens=%d valid=no",
            model,
            time.monotonic() - started,
            prompt_tokens,
            eval_tokens,
        )
        raise ExtractionFailed(raw)

    def unload(self, model: str) -> None:
        self._request("POST", "/api/generate", {"model": model, "keep_alive": 0}, None)

    def ps(self) -> dict[str, int]:
        """Loaded model name -> memory size in bytes."""
        data = self._request("GET", "/api/ps", None, None)
        models = data.get("models")
        out: dict[str, int] = {}
        for item in models if isinstance(models, list) else []:
            if isinstance(item, dict) and "name" in item:
                out[str(item["name"])] = int(item.get("size") or 0)
        return out
