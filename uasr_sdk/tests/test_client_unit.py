"""
Unit tests for the UASR client against a small mock ASGI app.

These are fast and dependency-free (no backend import): they verify the
client marshals requests correctly, parses responses into typed models,
and raises the right exceptions on error responses. The CLI commands are
run the same way: the real ``uasr`` group, its client pointed at the fake.
"""
from __future__ import annotations

import json

import httpx
import pytest
from click.testing import CliRunner

from uasr_client import (
    AsyncUASRClient,
    UASRAPIError,
    UASRClient,
)
from uasr_client.cli import cli

# ─────────────────────────────────────────────────────────────────────
# A minimal fake UASR server as a raw ASGI/httpx handler
# ─────────────────────────────────────────────────────────────────────
_PROPOSALS = [
    {"id": "p1", "source_id": "orders", "repair": {"type": "rescale", "column": "amount", "factor": 100.0},
     "status": "pending", "summary": "column 'amount' changed units by a factor of 100: restoring it is proposed",
     "times_seen": 2, "rows_held": 2000, "proof": {"factor": 100.0}, "decided_by": None, "decision_note": None},
    {"id": "p2", "source_id": "returns", "repair": {"type": "rescale", "column": "refund", "factor": 100.0},
     "status": "approved", "summary": "column 'refund' changed units by a factor of 100: restoring it is proposed",
     "times_seen": 1, "rows_held": 800, "proof": {"factor": 100.0}, "decided_by": "alice", "decision_note": "cents"},
    {"id": "p3", "source_id": "tips", "repair": {"type": "rescale", "column": "tip", "factor": 100.0},
     "status": "expired", "summary": "column 'tip' changed units by a factor of 100: restoring it is proposed",
     "times_seen": 4, "rows_held": 50, "proof": {"factor": 100.0}, "decided_by": "alice", "decision_note": None},
]
# What a person may do to a proposal: the status it ends in, and the statuses it may start from (as the service rules).
_DECISIONS = {"approve": ("approved", ("pending", "rejected", "revoked", "expired")),
              "reject": ("rejected", ("pending",)),
              "revoke": ("revoked", ("approved",))}


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    body = json.loads(request.content) if request.content else {}

    if path == "/uasr/deployment":
        return httpx.Response(200, json={
            "state_backend": "memory", "repair_backend": "none",
            "mapek_enabled": False, "recovery_mode": "auto", "node_id": "test",
            "state_store_class": "InMemoryStateStore", "repair_backend_class": None,
        })
    if path == "/uasr/baseline":
        return httpx.Response(200, json={
            "status": "registered", "source_id": body["source_id"],
            "reference_version": "abc123", "row_count": len(body["rows"]),
            "columns": body["columns"],
        })
    if path == "/uasr/ingest":
        # simulate drift when any row has amount > 1000
        drifted = any(r.get("amount", 0) > 1000 for r in body.get("rows", []))
        if drifted:
            return httpx.Response(200, json={
                "status": "drift", "drift_detected": True, "batch_id": body["batch_id"],
                "drift_type": "statistical", "severity": "critical",
                "drift_event_id": "evt1", "recovery_id": "rec1",
                "shim_deployed": True, "post_kl": 0.01, "latency_seconds": 0.03,
                "gate": {"allowed": False, "similarity": -0.1, "threshold": 0.75,
                         "source_id": body["source_id"], "batch_id": body["batch_id"], "reason": "rejected"},
            })
        return httpx.Response(200, json={
            "status": "clean", "drift_detected": False, "batch_id": body["batch_id"],
            "gate": {"allowed": True, "similarity": 1.0, "threshold": 0.75,
                     "source_id": body["source_id"], "batch_id": body["batch_id"], "reason": ""},
        })
    if path == "/uasr/sources":
        return httpx.Response(200, json={"sources": [
            {"source_id": "orders", "has_active_baseline": True, "deployed_shims": 1},
        ], "count": 1})
    if path == "/uasr/metrics":
        return httpx.Response(200, json={"hu": 0.42, "resolution": 0.9, "events": 3})
    if path == "/uasr/proposals":
        params = request.url.params
        found = [p for p in _PROPOSALS if params["status"] in ("all", p["status"])
                 and params.get("source_id", p["source_id"]) == p["source_id"]][: int(params["limit"])]
        return httpx.Response(200, json={"proposals": found, "count": len(found)})
    if path.startswith("/uasr/proposals/"):  # before the recovery route below: it would swallow ".../approve"
        proposal_id, action = path.split("/")[3:]
        proposal = next((p for p in _PROPOSALS if p["id"] == proposal_id), None)
        if proposal is None:
            return httpx.Response(404, json={"detail": f"Proposal '{proposal_id}' not found"})
        to, allowed_from = _DECISIONS[action]
        if proposal["status"] not in allowed_from:
            return httpx.Response(409, json={
                "detail": f"Proposal '{proposal_id}' is '{proposal['status']}', so it cannot be {to}"})
        decided = {**proposal, "status": to, "decided_by": body["approver"],
                   "decision_note": body.get("note") or body.get("reason")}
        return httpx.Response(200, json={"status": to, "proposal": decided})
    if path.endswith("/approve"):
        return httpx.Response(200, json={"status": "approved", "recovery_id": path.split("/")[3]})
    if path == "/uasr/nonexistent":
        return httpx.Response(404, json={"detail": "not found"})
    return httpx.Response(404, json={"detail": f"no route {path}"})


@pytest.fixture
def client() -> UASRClient:
    transport = httpx.MockTransport(_handler)
    c = UASRClient("http://test", transport=transport)
    yield c
    c.close()


# ─────────────────────────────────────────────────────────────────────
# Sync tests
# ─────────────────────────────────────────────────────────────────────
def test_deployment(client: UASRClient) -> None:
    info = client.deployment()
    assert info.state_backend == "memory"
    assert info.state_store_class == "InMemoryStateStore"
    assert info.mapek_enabled is False


def test_register_baseline_infers_columns(client: UASRClient) -> None:
    rows = [{"amount": 1.0}, {"amount": 2.0}]
    res = client.register_baseline("orders", rows)
    assert res.status == "registered"
    assert res.row_count == 2
    assert res.columns == ["amount"]
    assert res.reference_version == "abc123"


def test_ingest_clean(client: UASRClient) -> None:
    res = client.ingest("orders", [{"amount": 5.0}], batch_id="b1")
    assert res.drift_detected is False
    assert res.status == "clean"
    assert res.gate.allowed is True


def test_ingest_drift(client: UASRClient) -> None:
    res = client.ingest("orders", [{"amount": 9999.0}], batch_id="b2")
    assert res.drift_detected is True
    assert res.severity == "critical"
    assert res.shim_deployed is True
    assert res.gate.allowed is False
    assert res.post_kl == pytest.approx(0.01)


def test_sources(client: UASRClient) -> None:
    srcs = client.sources()
    assert len(srcs) == 1
    assert srcs[0].source_id == "orders"
    assert srcs[0].deployed_shims == 1


def test_metrics_permissive_extra_fields(client: UASRClient) -> None:
    m = client.metrics()
    d = m.model_dump()
    assert d["hu"] == 0.42
    assert d["events"] == 3


def test_approve(client: UASRClient) -> None:
    out = client.approve("rec1", approver="alice", note="ok")
    assert out["status"] == "approved"


def test_api_error_raised(client: UASRClient) -> None:
    with pytest.raises(UASRAPIError) as ei:
        client._request("GET", "/uasr/nonexistent")
    assert ei.value.status_code == 404
    assert "not found" in str(ei.value.detail)


# ─────────────────────────────────────────────────────────────────────
# Async parity
# ─────────────────────────────────────────────────────────────────────
async def test_async_ingest_drift() -> None:
    transport = httpx.MockTransport(_handler)
    async with AsyncUASRClient("http://test", transport=transport) as c:
        res = await c.ingest("orders", [{"amount": 9999.0}], batch_id="b2")
        assert res.drift_detected is True
        assert res.severity == "critical"


async def test_async_baseline_and_sources() -> None:
    transport = httpx.MockTransport(_handler)
    async with AsyncUASRClient("http://test", transport=transport) as c:
        res = await c.register_baseline("orders", [{"amount": 1.0}])
        assert res.row_count == 1
        srcs = await c.sources()
        assert srcs[0].source_id == "orders"


# ─────────────────────────────────────────────────────────────────────
# CLI: proposals (repairs a batch supports but cannot prove, for a person to decide on)
# ─────────────────────────────────────────────────────────────────────
def _cli_against(monkeypatch: pytest.MonkeyPatch, handler):
    """The real ``uasr`` command group, with its client talking to ``handler`` instead of a service."""
    monkeypatch.setattr("uasr_client.cli.UASRClient",
                        lambda url, **kw: UASRClient(url, transport=httpx.MockTransport(handler), **kw))
    return lambda *args: CliRunner().invoke(cli, ["--url", "http://test", *args])


@pytest.fixture
def sent() -> list:
    """The requests the CLI under test made, in order."""
    return []


@pytest.fixture
def uasr(monkeypatch: pytest.MonkeyPatch, sent: list):
    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _handler(request)

    return _cli_against(monkeypatch, handle)


def _ok(result) -> str:
    assert result.exit_code == 0, (result.output, repr(result.exception))
    return result.output


def test_cli_proposals_lists_the_pending_ones_by_default(uasr, sent) -> None:
    out = _ok(uasr("proposals"))
    assert dict(sent[-1].url.params) == {"status": "pending", "limit": "50"}
    assert out.split() == ["p1", "orders", "rescale(amount)", "x100", "pending", "seen=2", "held=2000"]


def test_cli_proposals_filters_by_status_and_source_and_shows_who_decided(uasr, sent) -> None:
    out = _ok(uasr("proposals", "--status", "all", "--source", "returns", "--limit", "5"))
    assert dict(sent[-1].url.params) == {"status": "all", "source_id": "returns", "limit": "5"}
    assert out.split() == ["p2", "returns", "rescale(refund)", "x100", "approved", "seen=1", "held=800", "by=alice"]


def test_cli_proposals_says_so_when_there_are_none(uasr) -> None:
    assert _ok(uasr("proposals", "--status", "rejected")).strip() == "no rejected proposals"
    assert _ok(uasr("proposals", "--status", "all", "--source", "nowhere")).strip() == "no proposals"


def test_cli_proposals_shows_what_to_check_before_approving(monkeypatch) -> None:
    warning = "The last batch's mean is 4.7 standard errors from the baseline's: check the currency before you approve this."
    found = [{**_PROPOSALS[0], "warning": warning}, _PROPOSALS[0]]
    uasr = _cli_against(monkeypatch, lambda request: httpx.Response(200, json={"proposals": found, "count": 2}))
    lines = _ok(uasr("proposals")).splitlines()
    assert len(lines) == 3 and lines[1].strip() == warning


@pytest.mark.parametrize("ended", [0, 2])
def test_cli_baseline_says_how_many_approvals_it_ended(monkeypatch, tmp_path, ended) -> None:
    history = tmp_path / "history.json"
    history.write_text(json.dumps([{"amount": 1.0}]), encoding="utf-8")
    uasr = _cli_against(monkeypatch, lambda request: httpx.Response(200, json={
        "status": "registered", "source_id": "orders", "reference_version": "abc123", "row_count": 1,
        "columns": ["amount"], "approvals_ended": ended}))
    out = _ok(uasr("baseline", "orders", "--file", str(history)))
    assert "registered baseline for 'orders'" in out and ("2 approval(s)" in out) == bool(ended)
    assert "ends the approvals" in _ok(uasr("baseline", "--help"))


def test_cli_approve_proposal_sends_the_decision_and_prints_the_proposal(uasr, sent) -> None:
    out = _ok(uasr("approve-proposal", "p1", "--approver", "alice", "--note", "the vendor moved to cents"))
    assert (sent[-1].method, sent[-1].url.path) == ("POST", "/uasr/proposals/p1/approve")
    assert json.loads(sent[-1].content) == {"approver": "alice", "note": "the vendor moved to cents"}
    proposal = json.loads(out)
    assert (proposal["id"], proposal["status"], proposal["decided_by"]) == ("p1", "approved", "alice")
    assert proposal["decision_note"] == "the vendor moved to cents"


def test_cli_approve_proposal_does_not_need_a_note(uasr, sent) -> None:
    _ok(uasr("approve-proposal", "p1", "--approver", "alice"))
    assert json.loads(sent[-1].content) == {"approver": "alice", "note": None}


def test_cli_approve_proposal_sends_how_long_the_approval_lasts(uasr, sent) -> None:
    _ok(uasr("approve-proposal", "p1", "--approver", "alice", "--expires-in-days", "7"))
    assert json.loads(sent[-1].content) == {"approver": "alice", "note": None, "expires_in_days": 7}


@pytest.mark.parametrize("days", ["0", "366"])
def test_cli_an_approval_lasts_from_a_day_to_a_year(uasr, sent, days) -> None:
    result = uasr("approve-proposal", "p1", "--approver", "alice", "--expires-in-days", days)
    assert result.exit_code == 2 and "1<=x<=365" in result.output
    assert sent == []  # nothing was decided


def test_cli_a_lapsed_approval_is_listed_as_expired_and_can_be_approved_again(uasr) -> None:
    out = _ok(uasr("proposals", "--status", "expired"))
    assert out.split() == ["p3", "tips", "rescale(tip)", "x100", "expired", "seen=4", "held=50", "by=alice"]
    assert json.loads(_ok(uasr("approve-proposal", "p3", "--approver", "alice")))["status"] == "approved"


@pytest.mark.parametrize("command, proposal_id, status", [
    ("reject-proposal", "p1", "rejected"),
    ("revoke-proposal", "p2", "revoked"),
])
def test_cli_reject_and_revoke_proposal_send_the_reason(uasr, sent, command, proposal_id, status) -> None:
    out = _ok(uasr(command, proposal_id, "--approver", "alice", "--reason", "that is a euro feed"))
    assert (sent[-1].method, sent[-1].url.path) == ("POST", f"/uasr/proposals/{proposal_id}/{command.split('-')[0]}")
    assert json.loads(sent[-1].content) == {"approver": "alice", "reason": "that is a euro feed"}
    proposal = json.loads(out)
    assert (proposal["id"], proposal["status"], proposal["decided_by"]) == (proposal_id, status, "alice")
    assert proposal["decision_note"] == "that is a euro feed"


@pytest.mark.parametrize("args, missing", [
    (("approve-proposal", "p1"), "--approver"),
    (("reject-proposal", "p1", "--approver", "alice"), "--reason"),
    (("reject-proposal", "p1", "--reason", "euro feed"), "--approver"),
    (("revoke-proposal", "p2", "--approver", "alice"), "--reason"),
    (("revoke-proposal", "p2", "--reason", "euro feed"), "--approver"),
])
def test_cli_a_decision_names_who_made_it_and_why(uasr, sent, args, missing) -> None:
    result = uasr(*args)
    assert result.exit_code == 2 and f"Missing option '{missing}'" in result.output
    assert sent == []  # nothing was decided


@pytest.mark.parametrize("args, status, detail", [
    (("approve-proposal", "nope", "--approver", "alice"), 404, "Proposal 'nope' not found"),
    (("approve-proposal", "p2", "--approver", "alice"), 409, "Proposal 'p2' is 'approved', so it cannot be approved"),
    (("reject-proposal", "p2", "--approver", "alice", "--reason", "late"), 409,
     "Proposal 'p2' is 'approved', so it cannot be rejected"),
    (("revoke-proposal", "p1", "--approver", "alice", "--reason", "x"), 409,
     "Proposal 'p1' is 'pending', so it cannot be revoked"),
])
def test_cli_a_refused_decision_is_a_clean_failure(uasr, args, status, detail) -> None:
    result = uasr(*args)
    assert result.exit_code == 1 and f"Error: API error {status}: {detail}" in result.output


def test_cli_proposals_reports_a_service_that_cannot_be_reached(monkeypatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    result = _cli_against(monkeypatch, refuse)("proposals")
    assert result.exit_code == 1 and "Error: connection failed" in result.output


def test_cli_help_lists_the_proposal_commands(uasr) -> None:
    out = _ok(uasr("--help"))
    for name in ("proposals", "approve-proposal", "reject-proposal", "revoke-proposal"):
        assert name in out
