"""BUG-706: Groq withdrew the model AURA asked for, and each request was sent twice before the next provider answered.

The real Groq library talks to a small server in this process."""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from shared.config import AuraSettings
from shared.llm_provider import GroqProvider, LLMProvider, LLMRateLimitError, _FallbackProvider

OFFERED = AuraSettings.model_fields["groq_model"].default


class _Groq(ThreadingHTTPServer):
    """Offers one model. ``busy`` requests are refused with "come back in ``retry_after`` seconds"."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests, self.busy, self.retry_after, self.content = [], 0, 1, "yes"


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, asked["model"]))
        if asked["model"] != OFFERED:
            return self._answer(404, {"error": {"message": f"The model `{asked['model']}` does not exist or you do "
                                                           "not have access to it.", "code": "model_not_found"}})
        if len(self.server.requests) <= self.server.busy:
            return self._answer(429, {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
                                {"retry-after": str(self.server.retry_after)})
        self._answer(200, {"id": "1", "object": "chat.completion", "created": 1, "model": OFFERED, "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": self.server.content}}]})

    def _answer(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class _Next(LLMProvider):
    provider_name = "next"

    def generate(self, prompt, **kwargs):
        return '{"from": "next"}'

    def is_available(self):
        return True


@pytest.fixture
def groq(monkeypatch):
    server = _Groq()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GROQ_API_KEY", "a-key")
    monkeypatch.setenv("GROQ_BASE_URL", f"http://127.0.0.1:{server.server_port}/openai/v1")
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    yield server
    server.shutdown()
    server.server_close()


def _chain(provider):
    return _FallbackProvider(provider, [provider, _Next()])


def test_the_default_model_is_the_one_in_the_settings(groq):
    assert GroqProvider().generate("Hello") == "yes"
    assert groq.requests == [("/openai/v1/chat/completions", OFFERED)]


@pytest.mark.parametrize("library", [True, False])
def test_a_withdrawn_model_costs_one_request_and_is_named_in_the_log(groq, monkeypatch, caplog, library):
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    provider = GroqProvider()
    if not library:
        provider._client = "httpx"
    with caplog.at_level(logging.ERROR, logger="shared.llm_provider"):
        assert _chain(provider).generate_json("Hello") == {"from": "next"}
    assert len(groq.requests) == 1
    assert "llama-3.3-70b-versatile" in caplog.text and "GROQ_MODEL" in caplog.text


@pytest.mark.parametrize("ask", ["generate", "generate_json"])
def test_at_its_rate_limit_the_next_provider_answers_at_once(groq, ask):
    groq.busy, groq.retry_after = 99, 20
    started = time.monotonic()
    assert "next" in str(getattr(_chain(GroqProvider()), ask)("Hello"))
    assert time.monotonic() - started < 10
    assert len(groq.requests) == 1


def test_the_only_provider_waits_as_long_as_groq_asks(groq):
    groq.busy = 1
    provider = GroqProvider()
    assert _FallbackProvider(provider, [provider]).generate("Hello") == "yes"
    assert len(groq.requests) == 2


def test_a_limit_that_does_not_pass_is_reported_as_one(groq):
    groq.busy, groq.retry_after = 99, 0.01
    with pytest.raises(LLMRateLimitError):
        GroqProvider().generate("Hello")


@pytest.mark.parametrize("library", [True, False])
def test_an_empty_answer_goes_to_the_next_provider(groq, library):
    """A model that thinks first can use up its whole allowance before the answer starts."""
    groq.content = ""
    provider = GroqProvider()
    if not library:
        provider._client = "httpx"
    assert _chain(provider).generate("Hello") == '{"from": "next"}'
