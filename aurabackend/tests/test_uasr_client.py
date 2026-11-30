"""The drop-in UASR client, against a fake service that speaks the same contract.

The fake signs its receipts with real Ed25519 keys through the server's own receipt module, so these
tests also prove the client's offline verifier accepts what the server produces and refuses anything
changed on the way. No ledger is involved (a sync fake cannot use the async ledger); the ledger link is
a stand-in that the signature covers."""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "uasr_sdk" / "src"))

import uasr_client  # noqa: E402
from uasr_client import ReceiptError, UASRAPIError, UASRClient, UASRError, to_rows  # noqa: E402
from uasr_client import receipt as client_receipt  # noqa: E402

from shared.receipt_keys import Keyring  # noqa: E402
from uasr import receipts as server_receipts  # noqa: E402

BASELINE = [{"order_id": i, "amount": 10.0 + i} for i in range(1, 6)]
DRIFTED = [{"order_id": 6, "amount": 1100}, {"order_id": 7, "amount": 1200}, {"order_id": 7, "amount": 1200}]


class FakeUASR:
    """Just enough of the gateway's /uasr surface. ``respond`` builds the heal response."""

    def __init__(self, keyring: Keyring, respond=None, echo_mode=True, receipt=True, tamper=None):
        self.ring = keyring
        self.calls = []
        self.baselines = set()
        self.respond = respond or self._clean
        self.echo_mode = echo_mode
        self.receipt = receipt
        self.tamper = tamper

    @staticmethod
    def _clean(rows, mode):
        return {"status": "clean", "healed": True, "degraded": False, "drift_detected": False, "rows": rows,
                "quarantined_rows": [], "repairs": [], "alerts": [],
                "canary": {"opened": [], "kept": [], "rolled_back": []}}

    def _receipt(self, body_in, response):
        rows = body_in["rows"]
        body = server_receipts.build_body(
            tenant_id="acme", source_id=body_in["source_id"], batch_id=body_in.get("batch_id") or "server-assigned",
            mode=body_in["mode"],
            sent_count=len(rows), sent_sha256=server_receipts.rows_sha256(rows),
            rows_digest=server_receipts.rows_sha256(response["rows"]),
            quarantined_digest=server_receipts.rows_sha256(response["quarantined_rows"]), response=response)
        ledger = {"seq": len(self.calls), "ts": "2026-11-30T00:00:00+00:00", "prev_hash": "", "record_hash": "0" * 64,
                  "cert_hash": server_receipts.sha256_of(body)}
        kid, _ = self.ring.current()
        signed = server_receipts.canonical_bytes({"body": body, "ledger": ledger, "kid": kid, "alg": "EdDSA"})
        _, signature = self.ring.sign(signed)
        return {"body": body, "ledger": ledger, "kid": kid, "alg": "EdDSA", "signature": signature}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, body, dict(request.headers)))
        if path.endswith("/uasr/receipts/keys"):
            return httpx.Response(200, json={"keys": self.ring.public_keys()})
        if path.endswith("/uasr/baseline"):
            existed = body["source_id"] in self.baselines
            self.baselines.add(body["source_id"])
            return httpx.Response(200, json={"status": "exists" if existed and body.get("only_if_absent") else "registered"})
        if path.endswith("/uasr/heal"):
            response = self.respond(body["rows"], body["mode"])
            if self.echo_mode:
                response["mode"] = body["mode"]
            if self.receipt:
                response["receipt"] = self._receipt(body, response)
            if self.tamper:
                self.tamper(response)
            return httpx.Response(200, json=response)
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def ring(tmp_path):
    return Keyring(tmp_path / "keys")


def make(fake, **kwargs):
    return UASRClient("https://aura.test/api/v1", api_key="t0ken", transport=httpx.MockTransport(fake), **kwargs)


# ── input ────────────────────────────────────────────────────────────────────────────────

def test_rows_are_plain_json_and_floats_are_not_rounded():
    rows = to_rows([{"a": 0.1 + 0.2, "b": float("nan"), "c": float("inf"), "d": "café"}])
    assert rows == [{"a": 0.30000000000000004, "b": None, "c": None, "d": "café"}]


def test_a_dataframe_becomes_rows_without_numpy_types_or_nan():
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    frame = pd.DataFrame({"id": np.array([1, 2], dtype="int64"), "price": [1.5, np.nan], "name": ["a", None],
                          "when": pd.to_datetime(["2026-01-01", "2026-01-02"])})
    rows = to_rows(frame)
    assert rows == [{"id": 1, "price": 1.5, "name": "a", "when": "2026-01-01T00:00:00"},
                    {"id": 2, "price": None, "name": None, "when": "2026-01-02T00:00:00"}]
    assert all(type(r["id"]) is int for r in rows)
    json.dumps(rows, allow_nan=False)


def test_anything_else_is_refused():
    with pytest.raises(TypeError):
        to_rows("not rows")
    with pytest.raises(TypeError):
        to_rows({"a": 1})


def test_an_unknown_mode_is_refused_at_once():
    with pytest.raises(ValueError):
        UASRClient("https://aura.test", mode="yolo")
    with pytest.raises(ValueError):
        UASRClient("https://aura.test").heal("s", BASELINE, mode="yolo")


# ── the call ─────────────────────────────────────────────────────────────────────────────

def test_heal_returns_the_five_things_and_verifies_the_receipt(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    clean, quarantined, repairs, alerts, receipt = uasr.heal("vendor_orders", BASELINE)
    assert clean == BASELINE and quarantined == [] and repairs == [] and alerts == []
    assert receipt["body"]["mode"] == "quarantine_only" and receipt["kid"]
    result = uasr.heal("vendor_orders", BASELINE)
    assert len(result) == 5 and result[0] == BASELINE and result.verify().trusted
    assert fake.calls[0][3]["authorization"] == "Bearer t0ken"


def test_the_first_batch_seeds_the_baseline_once_per_source(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    first = uasr.heal("s1", BASELINE)
    second = uasr.heal("s1", BASELINE)
    other = uasr.heal("s2", BASELINE)
    baseline_calls = [c for c in fake.calls if c[1].endswith("/uasr/baseline")]
    assert [c[2]["source_id"] for c in baseline_calls] == ["s1", "s2"]
    assert all(c[2]["only_if_absent"] is True for c in baseline_calls)
    assert first.baselined and not second.baselined and other.baselined


def test_an_explicit_baseline_does_not_replace_unless_asked(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    uasr.baseline("s1", BASELINE)
    assert uasr.baseline("s1", DRIFTED)["status"] == "exists"
    assert uasr.baseline("s1", DRIFTED, replace=True)["status"] == "registered"


def test_quarantine_only_is_the_default_and_proposals_are_marked_not_applied(ring):
    def respond(rows, mode):
        return {"status": "quarantined", "healed": False, "degraded": True, "drift_detected": True,
                "drift_type": "unit_change", "rows": [],
                "quarantined_rows": [{"index": i, "row": r, "reason": "a proven rescale (x100) would change this row"}
                                     for i, r in enumerate(rows)],
                "repairs": [], "proposed_repairs": [{"type": "rescale", "column": "amount", "proof": {"factor": 100}}],
                "alerts": [], "canary": {"opened": [], "kept": [], "rolled_back": []}}

    uasr = make(FakeUASR(ring, respond=respond))
    result = uasr.heal("s1", DRIFTED)
    assert result.mode == "quarantine_only" and result.clean_rows == []
    assert [q["row"] for q in result.quarantined_rows] == DRIFTED
    assert result.repairs == [{"type": "rescale", "column": "amount", "proof": {"factor": 100}, "applied": False}]
    assert result.verify().trusted


def test_auto_heal_proven_marks_repairs_applied(ring):
    def respond(rows, mode):
        fixed = [dict(r, amount=r["amount"] / 100) for r in rows]
        return {"status": "healed", "healed": True, "degraded": False, "drift_detected": True, "rows": fixed,
                "quarantined_rows": [], "repairs": [{"type": "rescale", "column": "amount", "proof": {"factor": 100}}],
                "alerts": [], "canary": {"opened": [], "kept": [], "rolled_back": []}}

    fake = FakeUASR(ring, respond=respond)
    result = make(fake).heal("s1", DRIFTED, mode="auto_heal_proven")
    assert [c for c in fake.calls if c[1].endswith("/uasr/heal")][-1][2]["mode"] == "auto_heal_proven"
    assert [r["amount"] for r in result.clean_rows] == [11.0, 12.0, 12.0]
    assert result.repairs[0]["applied"] is True and result.healed and result.verify().trusted


def test_a_server_that_does_not_confirm_quarantine_only_is_refused(ring):
    with pytest.raises(UASRError, match="did not confirm"):
        make(FakeUASR(ring, echo_mode=False)).heal("s1", BASELINE)


# ── the receipt ──────────────────────────────────────────────────────────────────────────

def test_rows_changed_on_the_way_are_caught(ring):
    def tamper(response):
        response["rows"][0]["amount"] = 999999

    with pytest.raises(ReceiptError, match="not the ones"):
        make(FakeUASR(ring, tamper=tamper)).heal("s1", BASELINE)


def test_a_receipt_edited_on_the_way_is_caught(ring):
    def tamper(response):
        response["receipt"]["body"]["counts"]["sent"] = 99

    with pytest.raises(ReceiptError):
        make(FakeUASR(ring, tamper=tamper)).heal("s1", BASELINE)


def test_a_missing_receipt_is_an_error_unless_verification_is_off(ring):
    with pytest.raises(ReceiptError, match="no receipt"):
        make(FakeUASR(ring, receipt=False)).heal("s1", BASELINE)
    result = make(FakeUASR(ring, receipt=False), verify_receipts=False).heal("s1", BASELINE)
    assert result.receipt is None and result.clean_rows == BASELINE
    with pytest.raises(ReceiptError):
        result.verify()


def test_a_revoked_key_makes_its_receipts_untrusted(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    result = uasr.heal("s1", BASELINE)
    ring.revoke(result.receipt["kid"], "may have leaked")
    uasr.public_keys(refresh=True)
    check = result.verify()
    assert check.valid and not check.trusted and not check and "revoked" in " ".join(check.problems)
    # the key that took over signs the next batch, and that one is trusted
    assert uasr.heal("s2", BASELINE).verify().trusted


def test_a_rotation_between_batches_is_followed_by_refetching_the_keys(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    first = uasr.heal("s1", BASELINE)
    ring.rotate("scheduled")
    second = uasr.heal("s1", BASELINE)  # signed by a key the client has not seen yet
    assert first.receipt["kid"] != second.receipt["kid"]
    assert first.verify().trusted and second.verify().trusted and first.verify().key_status == "retired"
    assert len([c for c in fake.calls if c[1].endswith("/receipts/keys")]) == 2


def test_pinned_keys_are_never_refreshed_from_the_server(ring, tmp_path):
    fake = FakeUASR(ring)
    pinned = tmp_path / "keys.json"
    uasr = make(fake)
    uasr.heal("s1", BASELINE)
    uasr.save_public_keys(pinned)
    ring.rotate("scheduled")
    fake.calls.clear()
    strict = make(fake, pinned_keys=pinned)
    with pytest.raises(ReceiptError, match="no key"):
        strict.heal("s1", BASELINE)  # the new key is not in the file, and the server's list is not consulted
    assert not [c for c in fake.calls if c[1].endswith("/receipts/keys")]


def test_a_receipt_forged_with_another_key_is_caught(ring, tmp_path):
    stranger = Keyring(tmp_path / "other")
    fake = FakeUASR(stranger)  # signs with a key the key list the client trusts does not contain
    ring.current()
    trusted = ring.public_keys()
    with pytest.raises(ReceiptError):
        make(fake, pinned_keys=trusted).heal("s1", BASELINE)


# ── errors and edges ─────────────────────────────────────────────────────────────────────

def test_http_errors_say_what_the_service_said(ring):
    def deny(request):
        return httpx.Response(401, json={"detail": "Bearer token required"})

    uasr = UASRClient("https://aura.test", transport=httpx.MockTransport(deny))
    with pytest.raises(UASRAPIError, match="401.*Bearer token required"):
        uasr.heal("s1", BASELINE)


def test_an_empty_batch_makes_no_call(ring):
    fake = FakeUASR(ring)
    result = make(fake).heal("s1", [])
    assert fake.calls == [] and result.clean_rows == [] and result.status == "empty" and result.receipt is None


# ── the client and the server agree ──────────────────────────────────────────────────────

SAMPLES = [
    {"b": 1, "a": {"y": 2.5, "x": [1, "café", None]}},
    [{"a": 1}, {"a": 2}],
    {"n": float("nan"), "i": float("inf"), "j": -float("inf"), "ok": 1.5},
    {"deep": {"er": {"est": [True, False, None, 10 ** 20]}}},
    [],
]


@pytest.mark.parametrize("sample", SAMPLES)
def test_both_sides_produce_the_same_bytes_and_fingerprints(sample):
    assert client_receipt.canonical_bytes(sample) == server_receipts.canonical_bytes(sample)
    assert client_receipt.sha256_of(sample) == server_receipts.sha256_of(sample)
    if isinstance(sample, list):
        assert client_receipt.rows_sha256(sample) == server_receipts.rows_sha256(sample)


def test_the_package_exports_what_the_quickstart_uses():
    assert {"UASRClient", "HealResult", "UASRError", "ReceiptError", "verify_receipt"} <= set(uasr_client.__all__)
    assert copy.deepcopy(uasr_client.MODES) == ("quarantine_only", "auto_heal_proven")
