"""BUG-731: JSON that UASR cannot work with is refused with its reason; it used to end in a 500.

One half of an emoji ("\\ud83d") is legal in JSON and is what a text cut by its length ends in. UTF-8 has no form for
it. In a column's name it was even accepted from a new source, and then every later load of that source failed."""
import json
import math

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

import metadata_store.db as _metadata_db
from shared.middleware import register_exception_handlers
from uasr import service
from uasr.db import init_uasr_db

HALF = "\ud83d"


def _client(app=service.app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://uasr")


async def _post(client, path, body):
    return await client.post(path, content=body if isinstance(body, bytes) else json.dumps(body),
                             headers={"Content-Type": "application/json"})


@pytest.fixture
async def uasr(tmp_path):
    original = (_metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory)
    _metadata_db.DATABASE_URL = f"sqlite+aiosqlite:///{tmp_path / 'uasr.db'}"
    _metadata_db._engine = _metadata_db._session_factory = None
    await init_uasr_db()
    async with _client() as client:
        yield client
    await _metadata_db._engine.dispose()  # BUG-008: an undisposed aiosqlite engine hangs pytest
    _metadata_db.DATABASE_URL, _metadata_db._engine, _metadata_db._session_factory = original


@pytest.mark.parametrize("path", ["/uasr/baseline", "/uasr/heal", "/uasr/ingest"])
@pytest.mark.parametrize("place, body", {
    "source": {"source_id": f"shop{HALF}", "rows": [{"note": "x"}]},
    "column": {"source_id": "shop", "columns": [HALF], "rows": [{"note": "x"}]},
    "key of a row": {"source_id": "shop", "rows": [{"note": "x"}, {HALF: "x"}]},
    "cell": {"source_id": "shop", "rows": [{"note": "x"}, {"note": f"Great shoes {HALF}"}]},
    "nested cell": {"source_id": "shop", "rows": [{"note": {"tags": ["x", HALF]}}]},
    "metadata": {"source_id": "shop", "rows": [{"note": "x"}], "metadata": {"run_id": HALF}},
    "raw bytes": b'{"source_id": "shop", "rows": [{"note": "\xed\xa0\xbd"}]}',
}.items())
async def test_half_a_character_is_refused_and_the_source_still_works(uasr, path, place, body):
    refused = await _post(uasr, path, body)
    assert refused.status_code == 422, refused.text
    message = json.loads(refused.content)["detail"][0]["msg"]
    assert "half of a character" in message and "\\ud83d" in message
    if place == "cell":
        assert "Great shoes" in message, "it must say which text it is"
    whole = [{"note": "Great shoes 😀"}, {"note": None}]
    healed = await _post(uasr, "/uasr/heal", {"source_id": "shop", "rows": whole})
    assert healed.status_code == 200 and healed.json()["rows"] == whole


async def test_a_reason_with_half_a_character_is_refused(uasr):
    answer = await _post(uasr, "/uasr/recovery/none/reject", {"approver": "Ana", "reason": HALF})
    assert answer.status_code == 422 and "half of a character" in answer.text


@pytest.mark.parametrize("digits", [309, 5000])
async def test_a_text_with_more_digits_than_a_number_can_have_is_held_as_sent(uasr, digits):
    """Python refuses to read more than 4,300 digits, and no float holds more than 309."""
    assert (await _post(uasr, "/uasr/baseline", {"source_id": "n", "rows": [{"v": i} for i in range(30)]})).status_code == 200
    rows = [{"v": "1" * digits} for _ in range(30)]
    answer = await _post(uasr, "/uasr/heal", {"source_id": "n", "rows": rows})
    assert answer.status_code == 200, answer.text
    held = answer.json()
    assert held["rows"] == [] and [q["row"] for q in held["quarantined_rows"]] == rows


@pytest.mark.parametrize("key, reason", [
    (5, "must be a list of column names"),
    ("order_id", "must be a list of column names"),
    ([5], "must be a list of column names"),
    (["order_ID"], "names what is no column of these rows: order_ID"),
])
async def test_a_key_that_uasr_does_not_understand_is_refused(uasr, key, reason):
    """The caller asked for an exact duplicate check. A number gave a 500, and the others were ignored without a word."""
    body = {"source_id": "keyed", "rows": [{"order_id": i} for i in range(3)], "metadata": {"key_columns": key}}
    answer = await _post(uasr, "/uasr/baseline", body)
    assert answer.status_code == 422 and reason in answer.json()["detail"][0]["msg"], answer.text
    for good in (["order_id"], [], None):
        body["metadata"]["key_columns"] = good
        assert (await _post(uasr, "/uasr/baseline", body)).status_code == 200


@pytest.mark.parametrize("value", [math.nan, math.inf, HALF], ids=["nan", "infinity", "half"])
async def test_a_refusal_whose_value_json_cannot_repeat_is_still_a_refusal(value):
    """In every service: FastAPI's answer repeats the value that it refuses, and writing that failed."""
    class Order(BaseModel):
        paid: bool

    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/orders")
    async def order(body: Order):
        return body

    async with _client(app) as client:
        odd = await _post(client, "/orders", {"paid": value})
        assert odd.status_code == 422 and odd.json()["detail"][0]["loc"] == ["body", "paid"]
        plain = await _post(client, "/orders", {"paid": "perhaps"})
        assert plain.status_code == 422 and plain.json()["detail"][0]["input"] == "perhaps"
