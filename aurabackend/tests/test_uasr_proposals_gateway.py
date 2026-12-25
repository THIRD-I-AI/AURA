"""
ADR-002 phase 2c: the gateway's proxy for UASR's repair-proposal endpoints.

UASR files the repairs a batch supports but cannot prove as proposals that a
person approves, rejects or revokes (`/uasr/proposals*` in uasr/service.py). The
gateway is the only surface the frontend talks to, so each of those five
endpoints has a pass-through route in api_gateway/routers/pipelines.py.
test_uasr_gateway_facade_coverage.py guards that the routes exist; this file
guards that they behave as a proxy must (backend.md): forward the method, path,
query or body and the caller's Authorization header, and answer with UASR's own
status code instead of a 200 wrapped around an error body.

No UASR is started. The HTTP client `_uasr` builds is replaced with a recorder,
the way test_causal_gateway_facade_coverage.py exercises `_causal`; the real
/uasr/proposals handlers are covered by test_uasr_repair_proposals.py.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from typing import NamedTuple, Optional

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

V1 = "/api/v1"
UASR_URL = "http://uasr.internal:8009"
CALLER_AUTH = "Bearer caller-token"
PROPOSAL_ID = "9f3c1a7e5b2d4c60"  # ids are uuid4().hex[:16] (uasr/repair_proposals.py)

_APPROVE_BODY = {"approver": "alice", "note": "unit change confirmed with finance"}
_REJECT_BODY = {"approver": "alice", "reason": "not a unit change"}
_REVOKE_BODY = {"approver": "alice", "reason": "the source went back to whole units"}


class Route(NamedTuple):
    name: str
    method: str
    path: str  # under /api/v1, and identical on UASR
    body: Optional[dict]  # the JSON the caller sends
    timeout: int  # seconds the proxy gives UASR
    forwarded: dict  # what the proxy must hand httpx besides the method, url, headers and timeout


ROUTES = [
    Route("list", "GET", "/uasr/proposals", None, 15, {"params": {"status": "pending", "limit": 50}}),
    Route("detail", "GET", f"/uasr/proposals/{PROPOSAL_ID}", None, 15, {}),
    Route("approve", "POST", f"/uasr/proposals/{PROPOSAL_ID}/approve", _APPROVE_BODY, 30, {"json": _APPROVE_BODY}),
    Route("reject", "POST", f"/uasr/proposals/{PROPOSAL_ID}/reject", _REJECT_BODY, 30, {"json": _REJECT_BODY}),
    Route("revoke", "POST", f"/uasr/proposals/{PROPOSAL_ID}/revoke", _REVOKE_BODY, 30, {"json": _REVOKE_BODY}),
]
every_route = pytest.mark.parametrize("route", ROUTES, ids=lambda r: r.name)

_ENVELOPE = {"method", "url", "headers", "timeout"}


@pytest.fixture()
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv("AURA_AUDIT_DIR", str(tmp_path / "audit"))
    from api_gateway.main import app
    return TestClient(app)


@pytest.fixture()
def uasr(monkeypatch):
    """UASR as `_uasr` sees it: each proxied call is recorded in `.calls`, and the answer comes from `.status` and
    `.payload`, or is `.raises` when UASR is down."""
    from api_gateway.routers import pipelines

    upstream = SimpleNamespace(status=200, payload={"ok": True}, raises=None, calls=[])

    class _Response:
        def __init__(self):
            self.status_code = upstream.status
            self.text = ""

        def json(self):
            return upstream.payload

    class _Client:
        def __init__(self, *args, timeout=None, **kwargs):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, headers=None, **kwargs):
            upstream.calls.append({"method": method, "url": url, "headers": headers or {}, "timeout": self.timeout, **kwargs})
            if upstream.raises is not None:
                raise upstream.raises
            return _Response()

    monkeypatch.setattr(pipelines.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(pipelines, "_UASR_URL", UASR_URL)
    return upstream


def _call(gw, route, headers=None):
    return gw.request(route.method, f"{V1}{route.path}", json=route.body, headers=headers)


def _sole_call(uasr):
    assert len(uasr.calls) == 1, f"expected one proxied call, saw {uasr.calls}"
    return uasr.calls[0]


# ── what each route sends upstream ──────────────────────────────────────────────────────

@every_route
def test_forwards_method_path_body_auth_and_timeout(gw, uasr, route):
    r = _call(gw, route, {"Authorization": CALLER_AUTH})

    assert r.status_code == 200, r.text
    assert r.json() == uasr.payload
    call = _sole_call(uasr)
    assert call["method"] == route.method
    assert call["url"] == f"{UASR_URL}{route.path}"
    assert call["headers"].get("Authorization") == CALLER_AUTH
    assert call["timeout"] == route.timeout
    # Nothing but the expected query or body goes upstream: no stray params on a POST, no body on a GET.
    assert {k: v for k, v in call.items() if k not in _ENVELOPE} == route.forwarded


@pytest.mark.parametrize("status", ["pending", "approved", "rejected", "revoked", "all"])
def test_list_forwards_the_filters_it_is_given(gw, uasr, status):
    r = gw.get(
        f"{V1}/uasr/proposals",
        params={"status": status, "source_id": "orders_db", "limit": 5},
        headers={"Authorization": CALLER_AUTH},
    )

    assert r.status_code == 200, r.text
    call = _sole_call(uasr)
    assert call["url"] == f"{UASR_URL}/uasr/proposals"
    assert call["params"] == {"status": status, "source_id": "orders_db", "limit": 5}


def test_list_leaves_an_empty_source_id_out_of_the_query(gw, uasr):
    gw.get(f"{V1}/uasr/proposals", params={"source_id": ""})

    assert _sole_call(uasr)["params"] == {"status": "pending", "limit": 50}


# ── GET /uasr/proposals is the list, not a lookup ───────────────────────────────────────

def test_the_list_route_is_not_swallowed_by_the_detail_route(gw, uasr):
    uasr.payload = {"proposals": [], "count": 0}

    r = gw.get(f"{V1}/uasr/proposals", headers={"Authorization": CALLER_AUTH})

    assert r.status_code == 200, r.text
    assert r.json() == {"proposals": [], "count": 0}
    call = _sole_call(uasr)
    assert call["url"] == f"{UASR_URL}/uasr/proposals"  # the collection, not some proposal's id
    assert "params" in call


def test_the_literal_list_path_is_declared_before_the_parameterised_detail_path():
    """backend.md: FastAPI matches in declaration order. The two cannot collide while the detail path needs a trailing
    segment, but the order is the invariant: reshaping either path must not turn the list into a lookup."""
    from api_gateway.main import app

    gets = [r.path for r in app.routes if isinstance(r, APIRoute) and "GET" in r.methods]
    assert gets.index(f"{V1}/uasr/proposals") < gets.index(f"{V1}/uasr/proposals/{{proposal_id}}")


# ── what the caller gets back ───────────────────────────────────────────────────────────

# The proxy does not interpret a status; whatever UASR answers reaches the caller, body included.
UPSTREAM_ANSWERS = [
    pytest.param(404, {"detail": f"Proposal '{PROPOSAL_ID}' not found"}, id="404-unknown-or-other-tenant"),
    pytest.param(
        409, {"detail": f"Proposal '{PROPOSAL_ID}' is 'approved', so it cannot be approved"}, id="409-already-decided",
    ),
    pytest.param(
        422, {"detail": "status must be one of pending, approved, rejected, revoked, or all"}, id="422-bad-status",
    ),
    pytest.param(
        503,
        {"detail": "The audit ledger could not record the decision in time, so the decision was not made"},
        id="503-ledger-down",
    ),
]


@pytest.mark.parametrize("status, payload", UPSTREAM_ANSWERS)
@every_route
def test_upstream_status_and_body_reach_the_caller_unchanged(gw, uasr, route, status, payload):
    uasr.status, uasr.payload = status, payload

    r = _call(gw, route, {"Authorization": CALLER_AUTH})

    assert r.status_code == status
    assert r.json() == payload


@every_route
def test_a_caller_without_a_token_sends_none_and_gets_the_upstream_401(gw, uasr, route):
    uasr.status, uasr.payload = 401, {"detail": "Bearer token required"}

    r = _call(gw, route)

    # A 401 turned into a 200 with an error body is the failure backend.md warns about.
    assert r.status_code == 401
    assert r.json() == {"detail": "Bearer token required"}
    assert "Authorization" not in _sole_call(uasr)["headers"]


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout], ids=["refused", "timeout"])
@every_route
def test_an_unreachable_uasr_is_a_503_that_does_not_name_it(gw, uasr, route, failure):
    uasr.raises = failure("upstream down")

    r = _call(gw, route, {"Authorization": CALLER_AUTH})

    assert r.status_code == 503, r.text
    assert "uasr.internal" not in r.text


def test_a_malformed_request_is_refused_at_the_gateway_and_never_forwarded(gw, uasr):
    decisions = ("approve", "reject", "revoke")
    refused = [
        gw.get(f"{V1}/uasr/proposals", params={"limit": "many"}),
        *(gw.post(f"{V1}/uasr/proposals/{PROPOSAL_ID}/{d}") for d in decisions),  # no body at all
        *(gw.post(f"{V1}/uasr/proposals/{PROPOSAL_ID}/{d}", json=["not", "an", "object"]) for d in decisions),
    ]

    assert {r.status_code for r in refused} == {422}
    assert uasr.calls == []
