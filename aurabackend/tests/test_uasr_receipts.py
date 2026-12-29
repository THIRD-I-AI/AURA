"""UASR receipts: what a signed, ledger-chained receipt of a heal says and what it refuses to say.

Real Ed25519 keys in a temp keyring, a real SQLite audit ledger, no mocks."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import sys
import time
import uuid

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "uasr_sdk", "src"))

from uasr_client import receipt as SDK  # noqa: E402

from shared import audit_ledger as L  # noqa: E402
from shared.receipt_keys import Keyring  # noqa: E402
from uasr import receipts as R  # noqa: E402

SENT = [{"order_id": 1, "amount": 1250}, {"order_id": 2, "amount": 990}, {"order_id": 2, "amount": 990},
        {"order_id": 4, "amount": "x"}]
HEALED = [{"order_id": 1, "amount": 12.5}, {"order_id": 2, "amount": 9.9}]
HELD = [{"index": 2, "row": SENT[2], "reason": "duplicate order_id 2"},
        {"index": 3, "row": SENT[3], "reason": "amount is not a number"}]
RESPONSE = {
    "status": "healed", "healed": False, "degraded": True, "drift_detected": True, "drift_type": "unit_change",
    "rows": HEALED, "quarantined_rows": HELD,
    "repairs": [{"type": "rescale", "column": "amount", "proof": {"factor": 100, "rank_test_p": 0.7}}],
    "alerts": [{"type": "duplicates", "details": "1 duplicate key"}],
    "canary": {"opened": [{"type": "rescale", "column": "amount", "param": "100", "status": "watching",
                           "reason": None, "watch_id": "w1", "batches_seen": 0}], "kept": [], "rolled_back": []},
}


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    db = tmp_path / ("l_" + uuid.uuid4().hex + ".db")
    monkeypatch.setenv("AURA_LEDGER_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    L._engine = None
    L._session_factory = None
    L._schema_initialized = False
    L._tenant_locks.clear()
    await L.init_database()
    yield Keyring(tmp_path / "keys")
    await L.close_database()


async def _issue(ring, response=RESPONSE, mode="auto_heal_proven", tenant="acme"):
    return await R.issue_receipt(tenant_id=tenant, source_id="vendor_orders", batch_id="b1", mode=mode,
                                 sent_count=len(SENT), sent_sha256=R.rows_sha256(SENT), response=response,
                                 keyring=ring)


@pytest.mark.asyncio
async def test_a_receipt_describes_the_batch_without_containing_it(env):
    receipt = await _issue(env)
    body = receipt["body"]
    assert body["counts"] == {"sent": 4, "clean": 0, "repaired": 2, "quarantined": 2}
    assert body["mode"] == "auto_heal_proven" and body["source_id"] == "vendor_orders"
    assert body["repairs"][0]["type"] == "rescale" and body["repairs"][0]["proof_sha256"].startswith("sha256:")
    assert body["quarantine_reasons"] == sorted(
        [{"count": 1, "reason_sha256": R.sha256_of("amount is not a number")},
         {"count": 1, "reason_sha256": R.sha256_of("duplicate order_id 2")}], key=lambda d: d["reason_sha256"])
    assert body["alerts"] == [{"type": "duplicates", "sha256": R.sha256_of(RESPONSE["alerts"][0])}]
    opened = body["canary"]["opened"][0]
    assert opened["status"] == "watching" and "batches_seen" not in opened and "reason" not in opened
    # No row data in the receipt. As a whole word: a digest in 1 receipt of 200 has these four digits (BUG-735).
    assert not re.search(r"\b1250\b", str(receipt))
    assert "amount is not a number" not in str(receipt) and "1 duplicate key" not in str(receipt)


@pytest.mark.asyncio
async def test_a_cell_value_quoted_in_a_reason_alert_or_watch_never_reaches_the_receipt(env):
    # A hold reason quotes the cell that failed it, an alert the key it found, a watch its own text.
    secret = "SSN-123-45-6789"
    response = copy.deepcopy(RESPONSE)
    response["quarantined_rows"] = [{"index": 3, "row": SENT[3],
                                     "reason": f"column 'customer_id': value '{secret}' does not cast losslessly back to int"}]
    response["alerts"] = [{"type": "duplicates", "keys": [secret]}]
    response["canary"]["opened"][0]["reason"] = f"the value '{secret}' contradicts the repair"
    receipt = await _issue(env, response)
    assert secret not in json.dumps(receipt)
    check = R.verify_receipt(receipt, env.public_keys(), response=response, source_id="vendor_orders",
                             mode="auto_heal_proven")
    assert check.valid and check.trusted, check.problems


@pytest.mark.asyncio
async def test_a_salt_in_the_response_keeps_the_reason_digests_unguessable_from_the_receipt_alone(env):
    response = copy.deepcopy(RESPONSE)
    response["receipt_salt"] = "a grain of salt"
    receipt = await _issue(env, response)
    assert R.sha256_of("amount is not a number") not in json.dumps(receipt)  # what an unsalted receipt would show
    assert "a grain of salt" not in json.dumps(receipt)
    keys = env.public_keys()
    check = R.verify_receipt(receipt, keys, response=response, source_id="vendor_orders", mode="auto_heal_proven")
    assert check.valid and check.trusted, check.problems
    assert not R.verify_receipt(receipt, keys, response={k: v for k, v in response.items() if k != "receipt_salt"}).valid


@pytest.mark.asyncio
async def test_a_dict_whose_keys_are_not_text_digests_as_the_client_sees_it(env):
    response = copy.deepcopy(RESPONSE)
    response["alerts"] = [{"type": "x", "by_code": {1: "a", 2.5: "b", None: "c", False: "d"}}]
    receipt = await _issue(env, response)  # mixed keys cannot be sorted; the digest must not try to
    seen = json.loads(json.dumps(response))
    assert R.verify_receipt(receipt, env.public_keys(), response=seen).valid


@pytest.mark.asyncio
async def test_a_malformed_receipt_is_invalid_not_a_crash(env):
    receipt = await _issue(env)
    for broken in ({**receipt, "body": "x"}, {**receipt, "ledger": []}, {**receipt, "kid": 5}, {**receipt, "signature": None}):
        assert not R.verify_receipt(broken, env.public_keys()).valid


@pytest.mark.asyncio
async def test_the_receipt_is_bound_to_the_response_it_came_with(env):
    receipt = await _issue(env)
    keys = env.public_keys()
    ok = R.verify_receipt(receipt, keys, sent_rows=SENT, rows=HEALED, quarantined_rows=HELD, response=RESPONSE,
                          source_id="vendor_orders", mode="auto_heal_proven")
    assert ok.valid and ok.trusted, ok.problems

    def edited(**changes):
        response = copy.deepcopy(RESPONSE)
        for key, edit in changes.items():
            edit(response)
        return response

    edits = {
        "a repair removed": edited(r=lambda x: x["repairs"].clear()),
        "a repair's proof": edited(r=lambda x: x["repairs"][0]["proof"].update(factor=10)),
        "an alert removed": edited(r=lambda x: x["alerts"].clear()),
        "an alert's detail": edited(r=lambda x: x["alerts"][0].update(details="nothing to see")),
        "a hold reason": edited(r=lambda x: x["quarantined_rows"][0].update(reason="fine")),
        "a held row dropped": edited(r=lambda x: x["quarantined_rows"].pop()),
        "healed flipped": edited(r=lambda x: x.update(healed=True)),
        "a canary decision": edited(r=lambda x: x["canary"]["rolled_back"].append({"type": "rescale"})),
    }
    for name, response in edits.items():
        check = R.verify_receipt(receipt, keys, response=response, source_id="vendor_orders", mode="auto_heal_proven")
        assert not check.valid and any("not what the response says" in p for p in check.problems), name
    # a receipt that is genuine but for another source or mode is not this heal's receipt
    assert not R.verify_receipt(receipt, keys, response=RESPONSE, source_id="other_source").valid
    assert not R.verify_receipt(receipt, keys, response=RESPONSE, mode="quarantine_only").valid


@pytest.mark.asyncio
async def test_a_kept_new_column_is_not_counted_as_a_repair_of_rows(env):
    response = copy.deepcopy(RESPONSE)
    response["repairs"] = [{"type": "new_column", "column": "coupon", "proof": {}}]
    body = (await _issue(env, response, mode="quarantine_only"))["body"]
    assert body["counts"]["repaired"] == 0 and body["counts"]["clean"] == len(HEALED)


@pytest.mark.asyncio
async def test_a_stuck_ledger_costs_one_receipt_and_seconds_not_minutes(env, monkeypatch):
    async def stuck(**_):
        await asyncio.sleep(60)

    monkeypatch.setattr(L, "append_audit_with_retry", stuck)
    monkeypatch.setattr(R, "LEDGER_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await _issue(env)
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
async def test_a_receipt_verifies_against_the_key_list_and_the_data(env):
    receipt = await _issue(env)
    check = R.verify_receipt(receipt, env.public_keys(), sent_rows=SENT, rows=HEALED, quarantined_rows=HELD)
    assert check.valid and check.trusted and check.problems == [] and check.key_status == "active"


@pytest.mark.asyncio
async def test_any_edit_to_the_receipt_or_the_data_is_caught(env):
    receipt = await _issue(env)
    keys = env.public_keys()
    edits = {
        "quarantined count": lambda r: r["body"]["counts"].update(quarantined=0),
        "a repair": lambda r: r["body"]["repairs"].clear(),
        "the mode": lambda r: r["body"].update(mode="quarantine_only"),
        "the ledger link": lambda r: r["ledger"].update(seq=99),
        "the signature": lambda r: r.update(signature=r["signature"][:-4] + "AAAA"),
        "the key id": lambda r: r.update(kid="0" * 16),
    }
    for name, edit in edits.items():
        tampered = copy.deepcopy(receipt)
        edit(tampered)
        assert not R.verify_receipt(tampered, keys).valid, name
    assert not R.verify_receipt(receipt, keys, rows=HEALED + [{"order_id": 9}]).valid
    assert not R.verify_receipt(receipt, keys, sent_rows=SENT[:-1]).valid
    assert not R.verify_receipt(receipt, keys, quarantined_rows=[]).valid
    assert not R.verify_receipt({"body": {}}, keys).valid


@pytest.mark.asyncio
async def test_each_receipt_is_chained_into_the_tenants_ledger(env):
    first, second = await _issue(env), await _issue(env)
    assert first["ledger"]["seq"] == 1 and second["ledger"]["seq"] == 2
    assert second["ledger"]["prev_hash"] == first["ledger"]["record_hash"]
    assert (await L.verify_chain("acme"))["ok"] is True
    record = await L.record_for_cert("acme", first["ledger"]["cert_hash"])
    assert record is not None and record.kind == "uasr.heal" and record.subject_id == "vendor_orders"
    other = await _issue(env, tenant="globex")
    assert other["ledger"]["seq"] == 1  # chains are per tenant


@pytest.mark.asyncio
async def test_receipts_signed_before_a_rotation_still_verify_and_say_which_key(env):
    old = await _issue(env)
    env.rotate("scheduled")
    new = await _issue(env)
    keys = env.public_keys()
    assert old["kid"] != new["kid"]
    checked_old = R.verify_receipt(old, keys)
    assert checked_old.valid and checked_old.trusted and checked_old.key_status == "retired"
    assert R.verify_receipt(new, keys).key_status == "active"


@pytest.mark.asyncio
async def test_a_revoked_key_makes_its_receipts_untrusted_but_not_forgeries(env):
    receipt = await _issue(env)
    env.revoke(receipt["kid"], "the server may have been read")
    check = R.verify_receipt(receipt, env.public_keys())
    assert check.valid and not check.trusted and "revoked" in " ".join(check.problems)


@pytest.mark.asyncio
async def test_a_clean_batch_gets_a_receipt_too(env):
    clean = {"status": "clean", "healed": True, "degraded": False, "drift_detected": False, "rows": SENT,
             "quarantined_rows": [], "repairs": [], "alerts": [],
             "canary": {"opened": [], "kept": [], "rolled_back": []}}
    receipt = await _issue(env, response=clean)
    assert receipt["body"]["counts"] == {"sent": 4, "clean": 4, "repaired": 0, "quarantined": 0}
    assert R.verify_receipt(receipt, env.public_keys(), sent_rows=SENT, rows=SENT, quarantined_rows=[]).trusted


@pytest.mark.asyncio
async def test_quarantine_only_records_proposals_and_applies_nothing(env):
    held = [{"index": i, "row": r, "reason": "a proven rescale would change this row"} for i, r in enumerate(SENT)]
    response = dict(RESPONSE, repairs=[], rows=[], proposed_repairs=RESPONSE["repairs"], quarantined_rows=held)
    receipt = await _issue(env, response=response, mode="quarantine_only")
    body = receipt["body"]
    assert body["repairs"] == [] and body["proposed_repairs"][0]["type"] == "rescale"
    assert body["counts"] == {"sent": 4, "clean": 0, "repaired": 0, "quarantined": 4}


@pytest.mark.asyncio
async def test_a_receipt_names_the_approval_a_repair_ran_under_and_the_proposal_one_waits_on(env):
    approval = {"proposal_id": "ab12", "decided_by": "ops@acme.test", "decided_at": "2026-12-01T09:30:00",
                "expires_at": "2027-03-01T09:30:00"}
    applied = {"type": "rescale", "column": "amount", "proof": {"factor": 100.0, "approved": True, "approval": approval}}
    waiting = {"type": "rescale", "column": "fee", "proof": {"factor": 100.0}, "proposal_id": "cd34",
               "status": "pending", "times_seen": 2}
    response = dict(RESPONSE, repairs=[applied], proposed_repairs=[waiting])
    receipt = await _issue(env, response=response)
    assert receipt["body"]["proposals"] == [
        {"proposal_id": "ab12", "type": "rescale", "column": "amount", "status": "approved", "applied": True},
        {"proposal_id": "cd34", "type": "rescale", "column": "fee", "status": "pending", "applied": False}]
    # A client from before proposals recomputes these entries whole, so nothing may be added to them.
    for repair in receipt["body"]["repairs"] + receipt["body"]["proposed_repairs"]:
        assert set(repair) == {"type", "column", "proof_sha256"}
    assert "ops@acme.test" not in json.dumps(receipt)  # who decided is in the ledger, in the decision's own record
    record = await L.record_for_cert("acme", receipt["ledger"]["cert_hash"])
    assert record.payload["approvals"] == ["ab12"]

    keys = env.public_keys()
    assert R.verify_receipt(receipt, keys, response=response).trusted
    another = {**applied, "proof": {**applied["proof"], "approval": {**approval, "proposal_id": "ef56"}}}
    for edited in (dict(response, repairs=[another]),
                   dict(response, proposed_repairs=[dict(waiting, status="approved")]),
                   dict(response, proposed_repairs=[dict(waiting, proposal_id="ef56")])):
        assert not R.verify_receipt(receipt, keys, response=edited).valid


@pytest.mark.asyncio
async def test_a_receipt_without_approvals_says_nothing_about_them(env):
    receipt = await _issue(env)
    assert receipt["body"]["proposals"] == []
    record = await L.record_for_cert("acme", receipt["ledger"]["cert_hash"])
    assert "approvals" not in record.payload


def test_a_receipt_from_before_proposals_still_describes_its_response():
    earlier = {k: v for k, v in R.claims_of(RESPONSE).items() if k != "proposals"}
    assert R.claim_problems(earlier, RESPONSE) == SDK.claim_problems(earlier, RESPONSE) == []
    waiting = dict(RESPONSE, proposed_repairs=[{"type": "rescale", "column": "fee", "proof": {}, "proposal_id": "cd34"}])
    for claims in (R, SDK):  # and it cannot be passed off as the receipt of a heal that a person has a part in
        assert "the receipt's proposals is not what the response says" in claims.claim_problems(earlier, waiting)


def test_non_finite_numbers_in_a_batch_do_not_break_the_fingerprint():
    rows = [{"a": float("nan")}, {"a": float("inf")}, {"a": 1.5}]
    assert R.rows_sha256(rows) == R.rows_sha256([{"a": "NaN"}, {"a": "Infinity"}, {"a": 1.5}])
    assert R.rows_sha256(rows) != R.rows_sha256([{"a": 1.5}])


def test_the_fingerprint_depends_on_every_row_and_their_order():
    rows = [{"a": 1}, {"a": 2}, {"a": 3}]
    assert R.rows_sha256(rows) != R.rows_sha256(rows[::-1])
    assert R.rows_sha256(rows) != R.rows_sha256(rows[:2])
    assert R.rows_sha256([]) == R.rows_sha256(iter([]))
    # a row boundary is part of the fingerprint: two rows are not one row with the same text
    assert R.rows_sha256([{"a": 1}, {"b": 2}]) != R.rows_sha256([{"a": 1, "b": 2}])


@pytest.mark.asyncio
async def test_the_async_fingerprint_equals_the_plain_one_and_yields_to_the_loop():
    rows = [{"i": i, "s": "café"} for i in range(2503)]
    assert await R.rows_sha256_async(rows, every=100) == R.rows_sha256(rows)
    assert await R.rows_sha256_async([]) == R.rows_sha256([])


def test_the_canonical_form_ignores_key_order_and_keeps_unicode():
    assert R.canonical_bytes({"b": 1, "a": {"y": 2, "x": 3}}) == b'{"a":{"x":3,"y":2},"b":1}'
    assert R.canonical_bytes({"v": "café"}) == '{"v":"café"}'.encode("utf-8")
