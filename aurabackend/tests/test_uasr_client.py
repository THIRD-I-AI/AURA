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
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "uasr_sdk" / "src"))

from uasr_client import MODES, ReceiptError, UASRAPIError, UASRClient, UASRError, to_rows  # noqa: E402
from uasr_client import __all__ as PACKAGE_EXPORTS  # noqa: E402
from uasr_client import receipt as client_receipt  # noqa: E402
from uasr_client.client import KEY_CACHE_SECONDS  # noqa: E402

from shared.receipt_keys import Keyring  # noqa: E402
from uasr import receipts as server_receipts  # noqa: E402

BASELINE = [{"order_id": i, "amount": 10.0 + i} for i in range(1, 6)]
DRIFTED = [{"order_id": 6, "amount": 1100}, {"order_id": 7, "amount": 1200}, {"order_id": 7, "amount": 1200}]


class FakeUASR:
    """Just enough of the gateway's /uasr surface. ``respond`` builds the heal response."""

    def __init__(self, keyring: Keyring, respond=None, echo_mode=True, receipt=True, tamper=None, salt=False,
                 keys_down=False):
        self.ring = keyring
        self.calls = []
        self.baselines = set()
        self.respond = respond or self._clean
        self.echo_mode = echo_mode
        self.receipt = receipt
        self.tamper = tamper
        self.salt = salt
        self.keys_down = keys_down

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
            if self.keys_down:
                return httpx.Response(503, json={"detail": "the receipt signing keys cannot be read"})
            return httpx.Response(200, json={"keys": self.ring.public_keys()})
        if path.endswith("/uasr/baseline"):
            existed = body["source_id"] in self.baselines
            self.baselines.add(body["source_id"])
            return httpx.Response(200, json={"status": "exists" if existed and body.get("only_if_absent") else "registered"})
        if path.endswith("/uasr/heal"):
            response = self.respond(body["rows"], body["mode"])
            response["batch_id"] = body.get("batch_id") or "server-assigned"
            if self.salt:
                response["receipt_salt"] = f"salt-{len(self.calls)}"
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

def _repaired(rows, mode):
    return {"status": "healed", "healed": False, "degraded": True, "drift_detected": True, "drift_type": "unit_change",
            "rows": [dict(r, amount=r["amount"] / 100) for r in rows[:2]],
            "quarantined_rows": [{"index": 2, "row": rows[2], "reason": "column 'amount': value 1200 is repeated"}],
            "repairs": [{"type": "rescale", "column": "amount", "proof": {"factor": 100.0}}],
            "alerts": [{"type": "duplicates", "details": "1 repeated key"}],
            "canary": {"opened": [{"type": "rescale", "column": "amount", "param": "100.0", "status": "watching",
                                   "reason": None}], "kept": [], "rolled_back": []}}


def test_rows_changed_on_the_way_are_caught_by_the_receipt(ring):
    def tamper(response):
        response["rows"][0]["amount"] = 999999

    with pytest.raises(ReceiptError, match="not the ones"):
        make(FakeUASR(ring, respond=_repaired, tamper=tamper)).heal("s1", DRIFTED, mode="auto_heal_proven")


def test_rows_changed_on_the_way_in_quarantine_only_are_caught_without_the_receipt(ring):
    def tamper(response):
        response["rows"][0]["amount"] = 999999

    for verify in (True, False):
        with pytest.raises(UASRError, match="not the rows sent"):
            make(FakeUASR(ring, tamper=tamper), verify_receipts=verify).heal("s1", BASELINE)


def test_quarantine_only_refuses_rows_the_service_changed_even_with_a_valid_receipt(ring):
    # What a standing, operator-approved transform does when a service applies it regardless of the mode:
    # the receipt is genuine (it describes the changed rows) and says quarantine_only. Only the rows give it away.
    def shimmed(rows, mode):
        return {"status": "clean", "healed": True, "degraded": False, "drift_detected": False,
                "rows": [dict(r, amount=r["amount"] * 100) for r in rows], "quarantined_rows": [], "repairs": [],
                "alerts": [], "canary": {"opened": [], "kept": [], "rolled_back": []}}

    with pytest.raises(UASRError, match="clean row 0 is not the row that was sent"):
        make(FakeUASR(ring, respond=shimmed)).heal("s1", BASELINE)
    # auto_heal_proven is allowed to change rows: its receipt describes what it did
    assert make(FakeUASR(ring, respond=shimmed)).heal("s1", BASELINE, mode="auto_heal_proven").verify().trusted


def test_a_held_row_that_is_not_the_row_sent_or_sits_at_a_bad_position_is_refused(ring):
    def held(index, row):
        def respond(rows, mode):
            return {"status": "quarantined", "healed": False, "degraded": True, "drift_detected": True, "rows": [],
                    "quarantined_rows": [{"index": index, "row": row, "reason": "r"}], "repairs": [], "alerts": [],
                    "canary": {"opened": [], "kept": [], "rolled_back": []}}
        return respond

    for respond in (held(0, {"order_id": 1, "amount": 1}), held(99, BASELINE[0]), held(True, BASELINE[0])):
        with pytest.raises(UASRError, match="not the rows sent"):
            make(FakeUASR(ring, respond=respond)).heal("s1", BASELINE)


@pytest.mark.parametrize("edit", [
    lambda r: r["repairs"].clear(),
    lambda r: r["repairs"][0]["proof"].update(factor=10.0),
    lambda r: r["alerts"].clear(),
    lambda r: r["alerts"][0].update(details="nothing to see"),
    lambda r: r.update(healed=True),
    lambda r: r["canary"]["opened"].clear(),
    lambda r: r["canary"]["kept"].append({"type": "rescale", "column": "amount"}),
])
def test_a_response_edited_on_the_way_does_not_match_its_receipt(ring, edit):
    with pytest.raises(ReceiptError, match="not what the response says"):
        make(FakeUASR(ring, respond=_repaired, tamper=edit)).heal("s1", DRIFTED, mode="auto_heal_proven")


def test_a_genuine_receipt_for_another_source_or_mode_is_not_this_heals_receipt(ring):
    fake = FakeUASR(ring, respond=_repaired)

    def swap(source, mode):
        def tamper(response):
            body = {k: v for k, v in response.items() if k != "receipt"}
            response["receipt"] = fake._receipt({"source_id": source, "mode": mode, "rows": DRIFTED}, body)
        return tamper

    for source, mode in (("other_source", "auto_heal_proven"), ("s1", "quarantine_only")):
        fake.tamper = swap(source, mode)
        with pytest.raises(ReceiptError, match="not what the response says"):
            make(fake).heal("s1", DRIFTED, mode="auto_heal_proven")


def test_the_receipt_the_client_holds_contains_no_cell_value(ring):
    secret = "SSN-123-45-6789"

    def respond(rows, mode):
        out = _repaired(rows, mode)
        out["quarantined_rows"][0]["reason"] = f"column 'customer_id': value '{secret}' does not cast losslessly back to int"
        out["alerts"] = [{"type": "duplicates", "keys": [secret]}]
        return out

    result = make(FakeUASR(ring, respond=respond)).heal("s1", DRIFTED, mode="auto_heal_proven")
    assert secret in json.dumps(result.quarantined_rows)  # the response explains itself, in the caller's hands
    assert secret not in json.dumps(result.receipt) and result.verify().trusted


def test_a_missing_receipt_error_still_hands_back_what_was_healed(ring):
    with pytest.raises(ReceiptError, match="no receipt") as caught:
        make(FakeUASR(ring, receipt=False)).heal("s1", BASELINE)
    assert caught.value.result.clean_rows == BASELINE


def test_a_replayed_receipt_names_another_batch_and_is_refused(ring):
    fake = FakeUASR(ring, respond=_repaired)

    def replay(response):
        stale = {k: v for k, v in response.items() if k != "receipt"}
        response["receipt"] = fake._receipt({"source_id": "s1", "mode": "auto_heal_proven", "rows": DRIFTED,
                                             "batch_id": "yesterday"}, stale)

    fake.tamper = replay
    with pytest.raises(ReceiptError, match="batch_id is not what the response says"):
        make(fake).heal("s1", DRIFTED, mode="auto_heal_proven", batch_id="today")


def test_a_response_holds_the_salt_its_receipt_digests_use_and_the_receipt_does_not(ring):
    result = make(FakeUASR(ring, respond=_repaired, salt=True)).heal("s1", DRIFTED, mode="auto_heal_proven")
    salt = result.raw["receipt_salt"]
    assert salt and salt not in json.dumps(result.receipt) and result.verify().trusted
    reason = result.quarantined_rows[0]["reason"]
    assert client_receipt.sha256_of(reason) not in json.dumps(result.receipt)  # not guessable without the salt
    result.raw["receipt_salt"] = "another"  # checked with a different salt, a receipt describes nothing
    assert not result.verify().valid


def test_a_malformed_receipt_is_refused_not_a_crash(ring):
    def tamper(response):
        response["receipt"]["body"] = "not a body"

    with pytest.raises(ReceiptError, match="malformed"):
        make(FakeUASR(ring, tamper=tamper)).heal("s1", BASELINE)


def test_a_key_list_that_cannot_be_fetched_when_the_cache_expires_still_hands_back_the_result(ring):
    fake = FakeUASR(ring)
    uasr = make(fake)
    uasr.heal("s1", BASELINE)
    uasr._keys_at -= KEY_CACHE_SECONDS + 1
    fake.keys_down = True
    with pytest.raises(ReceiptError, match="could not be verified") as caught:
        uasr.heal("s1", BASELINE)
    assert caught.value.result.clean_rows == BASELINE


def test_dict_keys_are_written_as_json_text_would_write_them():
    assert to_rows([{"a": {True: 1, None: 2, 3: 4, "x": 5}}]) == [{"a": {"true": 1, "null": 2, "3": 4, "x": 5}}]


def test_a_long_lived_client_sees_a_revocation_once_its_key_list_expires(ring):
    uasr = make(FakeUASR(ring))
    result = uasr.heal("s1", BASELINE)
    ring.revoke(result.receipt["kid"], "may have leaked")
    assert result.verify().trusted  # the list it holds still says active
    uasr._keys_at -= KEY_CACHE_SECONDS + 1
    assert not result.verify().trusted


def test_odd_cell_types_become_plain_json():
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    rows = to_rows([{"d": Decimal("20.25"), "inf": Decimal("Infinity"), "na": pd.NA, "nat": pd.NaT,
                     "f32": np.float32("nan"), "i": np.int64(7), "b": np.bool_(True), "f": np.float64(1.5),
                     "ts": pd.Timestamp("2026-01-02"), "nested": {"k": [np.int32(1), None]}}])
    assert rows == [{"d": 20.25, "inf": None, "na": None, "nat": None, "f32": None, "i": 7, "b": True, "f": 1.5,
                     "ts": "2026-01-02T00:00:00", "nested": {"k": [1, None]}}]
    assert type(rows[0]["i"]) is int and rows[0]["b"] is True and type(rows[0]["f"]) is float
    json.dumps(rows, allow_nan=False)


def test_a_dataframe_with_duplicate_column_names_is_refused():
    pd = pytest.importorskip("pandas")
    with pytest.raises(ValueError, match="duplicate column names"):
        to_rows(pd.DataFrame([[1, 2]], columns=["a", "a"]))


def test_the_columns_of_the_whole_batch_are_sent_not_those_of_the_first_row(ring):
    fake = FakeUASR(ring)
    make(fake).heal("s1", [{"a": 1}, {"a": 2, "b": 3}, {"c": 4, "a": 5}])
    heal_call = next(c for c in fake.calls if c[1].endswith("/uasr/heal"))
    baseline_call = next(c for c in fake.calls if c[1].endswith("/uasr/baseline"))
    assert heal_call[2]["columns"] == ["a", "b", "c"] == baseline_call[2]["columns"]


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


def _claims_samples():
    odd = _repaired(DRIFTED, "auto_heal_proven")
    odd["alerts"] = [{"type": "null_spike", "share": 0.1 + 0.2, "columns": ["é", "x"], "big": 10 ** 20}]
    odd["canary"]["rolled_back"] = [{"type": "retype", "column": "q", "param": "str->int", "status": "rolled_back",
                                     "reason": "café ☕ contradicts the repair"}]
    odd["proposed_repairs"] = [{"type": "rename", "column": "amount", "proof": {"from": "order_total", "match": 0.995}},
                               {"type": "rescale", "column": "fee", "proof": {"factor": 100.0}, "proposal_id": "cd34",
                                "status": "pending", "times_seen": 2}]
    odd["repairs"].append({"type": "rescale", "column": "tax", "proof": {
        "factor": 100.0, "approved": True, "approval": {"proposal_id": "ab12", "decided_by": "ops@acme.test"}}})
    odd["alerts"][0]["by_code"] = {1: "a", 2.5: "b", None: "c", False: "d"}  # keys that are not text
    salted = _repaired(DRIFTED, "auto_heal_proven")
    salted["receipt_salt"] = "9f3a"
    return [_repaired(DRIFTED, "auto_heal_proven"), FakeUASR._clean(BASELINE, "quarantine_only"), odd, salted, {}]


@pytest.mark.parametrize("response", _claims_samples())
def test_both_sides_record_the_same_claims_of_a_response(response):
    # the client holds what came over the wire, which is JSON text: a dict key is text there
    assert client_receipt.claims_of(json.loads(json.dumps(response))) == server_receipts.claims_of(response)


def test_the_package_exports_what_the_quickstart_uses():
    assert {"UASRClient", "HealResult", "UASRError", "ReceiptError", "verify_receipt"} <= set(PACKAGE_EXPORTS)
    assert copy.deepcopy(MODES) == ("quarantine_only", "auto_heal_proven")
