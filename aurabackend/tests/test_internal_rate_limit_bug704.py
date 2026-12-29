"""BUG-704: the rate limit counts per address, and behind the gateway every request has the gateway's address."""
from fastapi.testclient import TestClient

from shared.config import settings


def _answers(app, path, times):
    client = TestClient(app)
    return [client.get(path).status_code for _ in range(times)]


def test_uasr_takes_the_pages_of_a_large_load():
    # A pipeline sends one request for each 2,000 rows, so 150 are 300,000 rows.
    from uasr.service import app
    assert _answers(app, "/uasr/receipts/keys", 150) == [200] * 150


def test_the_gateway_still_limits_each_visitor():
    from api_gateway.main import app
    answers = _answers(app, "/api/v1/nothing-here", settings.rate_limit_requests + 1)
    assert answers[-1] == 429 and 429 not in answers[:-1]
