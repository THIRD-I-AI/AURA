"""/uasr/heal modes and receipts, end to end against the REAL service app and a real drifting feed.

The service runs in this process on its own event loop (the same harness the vendor-feed demo uses),
with a temp keyring, a temp audit ledger and a temp metadata database. The client is the real SDK client.
Nothing about UASR is mocked."""
from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "src"))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "examples"))

import vendor_feed_demo as demo  # noqa: E402
from uasr_client import UASRClient  # noqa: E402


@pytest.fixture(scope="module")
def svc():
    service = demo.InProcessService()
    yield service
    service.shutdown()


def new_client(svc, mode):
    return UASRClient("http://uasr.local", transport=svc, mode=mode)


def new_source():
    return "verify_" + uuid.uuid4().hex[:8] + "_uasr"


def spec(day):
    return dict(next(s for d, _, s in demo.DROPS if d == day))


def seeded(svc, mode):
    client, source = new_client(svc, mode), new_source()
    client.baseline(source, demo.BASELINE())
    return client, source


# ── auto_heal_proven: what it applies, what it holds ──────────────────────────────────────

def test_auto_heal_applies_the_proven_repairs_and_holds_only_what_it_cannot_parse(svc):
    client, source = seeded(svc, "auto_heal_proven")
    sent = demo.vendor_orders(**spec("Tue"))
    result = client.heal(source, sent)
    assert result.mode == "auto_heal_proven"
    assert len(result.clean_rows) == 116 and len(result.quarantined_rows) == 4
    assert {(r["type"], r["column"], r["applied"]) for r in result.repairs} == {
        ("rename", "amount", True), ("retype", "qty", True)}
    assert all("amount" in r and "order_total" not in r and isinstance(r["qty"], int) for r in result.clean_rows)
    assert {q["row"]["qty"] for q in result.quarantined_rows} <= {"N/A", "three", "--"}
    assert all("does not cast losslessly" in q["reason"] for q in result.quarantined_rows)
    assert result.receipt["body"]["counts"] == {"sent": 120, "clean": 0, "repaired": 116, "quarantined": 4}


def test_omitting_the_mode_on_the_raw_api_keeps_the_old_behaviour(svc):
    client, source = seeded(svc, "auto_heal_proven")
    sent = demo.vendor_orders(**spec("Tue"))
    raw = client._request("POST", "/uasr/heal", json={"source_id": source, "rows": sent})
    assert raw["mode"] == "auto_heal_proven" and len(raw["rows"]) == 116 and raw["receipt"]["body"]["mode"] == "auto_heal_proven"


# ── quarantine_only: nothing is changed ───────────────────────────────────────────────────

def test_quarantine_only_changes_no_value_and_proposes_the_repairs(svc):
    client, source = seeded(svc, "quarantine_only")
    sent = demo.vendor_orders(**spec("Tue"))
    result = client.heal(source, sent)
    assert result.mode == "quarantine_only" and result.clean_rows == [] and not result.healed
    assert len(result.quarantined_rows) == 120
    assert {q["index"] for q in result.quarantined_rows} == set(range(120))
    assert all(q["row"] == sent[q["index"]] for q in result.quarantined_rows), "a held row was changed"
    assert {(r["type"], r["column"], r["applied"]) for r in result.repairs} == {
        ("rename", "amount", False), ("retype", "qty", False)}
    assert any("not changed (quarantine_only)" in q["reason"] for q in result.quarantined_rows)
    assert any("does not cast losslessly" in q["reason"] for q in result.quarantined_rows)  # their own reason is kept
    body = result.receipt["body"]
    assert body["repairs"] == [] and len(body["proposed_repairs"]) == 2 and body["mode"] == "quarantine_only"
    assert body["counts"] == {"sent": 120, "clean": 0, "repaired": 0, "quarantined": 120}


def test_a_clean_batch_comes_back_untouched_in_both_modes(svc):
    sent = demo.vendor_orders(**spec("Mon"))
    for mode in ("quarantine_only", "auto_heal_proven"):
        client, source = seeded(svc, mode)
        result = client.heal(source, sent)
        assert result.clean_rows == sent and result.quarantined_rows == [] and result.repairs == [] and result.healed


def test_duplicate_ids_are_an_alert_not_a_change_in_either_mode(svc):
    sent = demo.vendor_orders(n=120, start=1640, seed=4, dup=3)
    for mode in ("quarantine_only", "auto_heal_proven"):
        client, source = seeded(svc, mode)
        result = client.heal(source, sent)
        assert result.clean_rows == sent and result.quarantined_rows == []
        assert [a["type"] for a in result.alerts] == ["duplicate"] and result.degraded and not result.healed


def test_an_unapproved_unit_change_in_integer_cents_is_proposed_in_both_modes_and_never_applied(svc):
    sent = demo.vendor_orders(**spec("Thu"))
    for mode in ("auto_heal_proven", "quarantine_only"):
        client, source = seeded(svc, mode)
        result = client.heal(source, sent)
        assert result.clean_rows == [] and [q["row"] for q in result.quarantined_rows] == sent  # nothing changed
        assert [(r["type"], r["column"], r["applied"]) for r in result.repairs] == [("rescale", "amount", False)]
        assert result.repairs[0]["proof"]["factor"] == 100.0
        assert "proposed (see proposed_repairs) and not applied" in result.quarantined_rows[0]["reason"]


def test_a_unit_change_the_batch_cannot_pin_down_is_held_not_guessed_in_both_modes(svc):
    sent = demo.vendor_orders(**{**spec("Thu"), "n": 120})  # too few rows of a wide column to tell x100 from x80
    for mode in ("quarantine_only", "auto_heal_proven"):
        client, source = seeded(svc, mode)
        result = client.heal(source, sent)
        assert result.clean_rows == [] and len(result.quarantined_rows) == 120 and result.repairs == []
        assert all(q["row"] == sent[q["index"]] for q in result.quarantined_rows)
        assert "do not pin the scale down" in result.quarantined_rows[0]["reason"]


def test_rows_sent_equal_rows_returned_plus_rows_held(svc):
    for mode in ("quarantine_only", "auto_heal_proven"):
        for day in ("Mon", "Tue", "Wed", "Thu"):
            client, source = seeded(svc, mode)
            sent = demo.vendor_orders(**spec(day))
            result = client.heal(source, sent)
            assert len(result.clean_rows) + len(result.quarantined_rows) == len(sent), (mode, day)
            assert result.receipt["body"]["counts"]["sent"] == len(sent)


def test_an_unknown_mode_is_refused_by_the_service(svc):
    client, source = seeded(svc, "quarantine_only")
    response = client._http.post("/uasr/heal", json={"source_id": source, "rows": [{"a": 1}], "mode": "yolo"})
    assert response.status_code == 422


# ── receipts ──────────────────────────────────────────────────────────────────────────────

def test_every_receipt_verifies_and_any_change_to_the_data_is_refused(svc):
    client, source = seeded(svc, "auto_heal_proven")
    result = client.heal(source, demo.vendor_orders(**spec("Tue")))
    assert result.verify().trusted
    forged = [dict(r) for r in result.clean_rows]
    forged[0]["qty"] = 999
    check = client._verify_receipt(result.receipt, result.sent_rows, forged, result.quarantined_rows)
    assert not check.trusted and any("not the ones" in p for p in check.problems)


def test_receipts_are_chained_into_the_audit_ledger(svc):
    from shared import audit_ledger

    client, source = seeded(svc, "quarantine_only")
    first = client.heal(source, demo.vendor_orders(**spec("Mon"))).receipt
    second = client.heal(source, demo.vendor_orders(**spec("Tue"))).receipt
    assert second["ledger"]["seq"] == first["ledger"]["seq"] + 1
    assert second["ledger"]["prev_hash"] == first["ledger"]["record_hash"]
    tenant = first["body"]["tenant_id"]
    assert svc._run(audit_ledger.verify_chain(tenant))["ok"] is True
    record = svc._run(audit_ledger.record_for_cert(tenant, second["ledger"]["cert_hash"]))
    assert record is not None and record.kind == "uasr.heal" and record.subject_id == source


def test_a_rotation_keeps_old_receipts_verifiable_and_signs_new_ones_with_the_new_key(svc):
    from shared.receipt_keys import default_keyring

    client, source = seeded(svc, "quarantine_only")
    old = client.heal(source, demo.vendor_orders(**spec("Mon")))
    new_kid = default_keyring().rotate("test rotation")
    new = client.heal(source, demo.vendor_orders(**spec("Mon")))
    assert new.receipt["kid"] == new_kid != old.receipt["kid"]
    keys = {k["kid"]: k for k in client.public_keys(refresh=True)}
    assert keys[old.receipt["kid"]]["status"] == "retired" and keys[new_kid]["status"] == "active"
    check = old.verify()
    assert check.trusted and check.key_status == "retired"


def test_a_receipt_names_the_source_the_caller_knows_and_never_contains_row_data(svc):
    client, source = seeded(svc, "quarantine_only")
    sent = demo.vendor_orders(**spec("Tue"))
    receipt = client.heal(source, sent).receipt
    assert receipt["body"]["source_id"] == source
    body = json.dumps(receipt["body"])  # the signature is random text, so look at what is signed
    assert not any(row["customer_id"] in body or row["sku"] in body for row in sent), "a row value is in the receipt"


def test_a_cell_quoted_in_a_hold_reason_stays_out_of_the_receipt_in_both_modes(svc):
    # Tuesday's unparseable quantities are quoted in the reason a row is held with, in the response.
    sent = demo.vendor_orders(**spec("Tue"))
    for mode in ("quarantine_only", "auto_heal_proven"):
        client, source = seeded(svc, mode)
        result = client.heal(source, sent)
        reasons = " ".join(q["reason"] for q in result.quarantined_rows)
        assert "N/A" in reasons or "three" in reasons, "the response should explain itself with the value"
        body = json.dumps(result.receipt["body"])
        assert "N/A" not in body and "three" not in body and "does not cast" not in body
        assert result.verify().trusted  # and the digests still bind the reasons to the receipt


# ── what the independent review of PR 829 found ───────────────────────────────────────────

def test_every_response_names_its_batch_and_carries_the_salt_that_its_receipt_does_not(svc):
    for mode in ("quarantine_only", "auto_heal_proven"):
        for day in ("Mon", "Tue"):  # a clean response and a drift response
            client, source = seeded(svc, mode)
            result = client.heal(source, demo.vendor_orders(**spec(day)), batch_id=f"b-{mode}-{day}")
            assert result.raw["batch_id"] == result.receipt["body"]["batch_id"] == f"b-{mode}-{day}"
            salt = result.raw["receipt_salt"]
            assert len(salt) >= 16 and salt not in json.dumps(result.receipt) and result.verify().trusted


def test_the_same_hold_reasons_get_different_digests_in_two_receipts(svc):
    sent = demo.vendor_orders(**spec("Tue"))
    (a, source_a), (b, source_b) = seeded(svc, "auto_heal_proven"), seeded(svc, "auto_heal_proven")
    first = a.heal(source_a, sent).receipt["body"]["quarantine_reasons"]
    second = b.heal(source_b, sent).receipt["body"]["quarantine_reasons"]
    assert {d["reason_sha256"] for d in first}.isdisjoint({d["reason_sha256"] for d in second})
    assert sorted(d["count"] for d in first) == sorted(d["count"] for d in second)


def test_a_whole_response_replayed_for_a_later_call_is_refused(svc):
    import httpx
    from uasr_client import ReceiptError

    class Replay(httpx.BaseTransport):
        """The service, except that the second heal is answered with the first one's response."""

        def __init__(self):
            self.first = None

        def handle_request(self, request):
            response = svc.handle_request(request)
            if request.url.path.endswith("/uasr/heal"):
                if self.first is None:
                    self.first = (response.status_code, dict(response.headers), response.read())
                else:
                    return httpx.Response(self.first[0], headers=self.first[1], content=self.first[2], request=request)
            return response

    client = UASRClient("http://uasr.local", transport=Replay(), mode="quarantine_only")
    source, sent = new_source(), demo.vendor_orders(**spec("Mon"))
    client.baseline(source, demo.BASELINE())
    assert client.heal(source, sent, batch_id="monday-1").verify().trusted
    with pytest.raises(ReceiptError, match="batch_id is not what the response says"):
        client.heal(source, sent, batch_id="monday-2")  # identical rows, an earlier response: only the id differs


_CENTS_SHIM = '''
def transform(rows):
    return [dict(r, amount=round(r["amount"] * 100)) for r in rows]
'''


def test_quarantine_only_does_not_apply_a_standing_shim_an_operator_approved(svc):
    from uasr import service

    client, source = seeded(svc, "quarantine_only")
    service._loop.deploy_approved_shim(source, _CENTS_SHIM, "rec-approved-by-a-human")
    sent = demo.vendor_orders(**spec("Mon"))
    result = client.heal(source, sent)  # the client itself refuses rows that are not the rows sent
    assert result.clean_rows == sent and result.raw["shims_applied"] == 0 and result.verify().trusted


def test_a_stuck_ledger_gives_a_heal_without_a_receipt_in_seconds_not_minutes(svc, monkeypatch):
    import asyncio
    import time

    from uasr_client import ReceiptError

    from shared import audit_ledger
    from uasr import receipts

    async def stuck(**_):
        await asyncio.sleep(120)

    monkeypatch.setattr(audit_ledger, "append_audit_with_retry", stuck)
    monkeypatch.setattr(receipts, "LEDGER_TIMEOUT_SECONDS", 0.3)
    client, source = seeded(svc, "quarantine_only")
    sent = demo.vendor_orders(**spec("Mon"))
    started = time.monotonic()
    with pytest.raises(ReceiptError, match="did not answer in time") as caught:
        client.heal(source, sent)
    assert time.monotonic() - started < 15
    assert caught.value.result.clean_rows == sent and caught.value.result.receipt is None


def test_an_unreadable_keyring_is_a_503_on_the_key_list_and_a_named_cause_on_a_heal(svc, tmp_path, monkeypatch):
    from uasr_client import ReceiptError, UASRAPIError

    bad = tmp_path / "bad_keys"
    bad.mkdir()
    (bad / "keyring.json").write_text("{ not json", encoding="utf-8")
    client, source = seeded(svc, "quarantine_only")
    monkeypatch.setenv("AURA_RECEIPT_KEY_DIR", str(bad))
    with pytest.raises(UASRAPIError) as caught:
        client._request("GET", "/uasr/receipts/keys")
    assert caught.value.status_code == 503
    with pytest.raises(ReceiptError, match="keyring is unreadable") as heal_error:
        client.heal(source, demo.vendor_orders(**spec("Mon")))
    assert len(heal_error.value.result.clean_rows) == 120  # the rows are the caller's whatever happens to the receipt


# ── the whole story ───────────────────────────────────────────────────────────────────────

def test_the_vendor_feed_demo_tells_the_documented_story(svc):
    import httpx

    class Tap(httpx.BaseTransport):
        """The service, with every heal response it gave kept, by source."""

        def __init__(self):
            self.heals = {}

        def handle_request(self, request):
            response = svc.handle_request(request)
            if request.url.path.endswith("/uasr/heal"):
                self.heals.setdefault(json.loads(request.content)["source_id"], []).append(response.json())
            return response

    tap = Tap()
    out = demo.run_demo("http://uasr.local", transport=tap, quiet=True)
    q, a = "quarantine_only", "auto_heal_proven"
    assert out["Mon"][q]["clean"] == out["Mon"][a]["clean"] == 120
    assert (out["Tue"][a]["clean"], out["Tue"][a]["held"]) == (116, 4)
    assert (out["Tue"][q]["clean"], out["Tue"][q]["held"]) == (0, 120)
    assert out["Tue"][a]["applied"] == ["rename(amount)", "retype(qty)"] and out["Tue"][q]["proposed"] == out["Tue"][a]["applied"]
    assert out["Wed"][a]["clean"] == 120 and out["Wed"][a]["alerts"] == ["duplicate"] and out["Wed"][q]["held"] == 120
    for mode in (a, q):  # the first day of integer cents is held as sent and proposed, never applied, in either mode
        assert (out["Thu"][mode]["clean"], out["Thu"][mode]["held"]) == (0, 2000)
        assert out["Thu"][mode]["applied"] == [] and out["Thu"][mode]["proposed"] == ["rescale(amount)"]
    # a person approves the proposal of the auto_heal_proven source, and only that one...
    assert len(out["proposals"]) == 1, out["proposals"]
    approval = out["proposals"][0]
    assert approval["status"] == "approved" and approval["decided_by"] == demo.APPROVER
    assert approval["source_id"] == out["sources"][a] and approval["repair"]["type"] == "rescale"
    # ...so Friday's cents are the dollars there, to the cent and under that approval...
    friday = tap.heals[out["sources"][a]][-1]
    assert (out["Fri"][a]["clean"], out["Fri"][a]["held"]) == (2000, 0)
    assert out["Fri"][a]["applied"] == ["rescale(amount)"] and out["Fri"][a]["proposed"] == []
    assert friday["rows"] == demo.vendor_orders(**{**spec("Fri"), "cents": False})
    assert [r["proof"]["approval"]["proposal_id"] for r in friday["repairs"]] == [approval["id"]]
    # ...and held as sent in the quarantine_only mode, where the proposal stays proposed
    held = tap.heals[out["sources"][q]][-1]
    assert (out["Fri"][q]["clean"], out["Fri"][q]["held"]) == (0, 2000)
    assert out["Fri"][q]["applied"] == [] and out["Fri"][q]["proposed"] == ["rescale(amount)"]
    assert [h["row"] for h in held["quarantined_rows"]] == demo.vendor_orders(**spec("Fri"))
    assert [(p["status"], p["times_seen"]) for p in held["proposed_repairs"]] == [("pending", 2)]
    assert all(m["receipt_trusted"] for day in ("Mon", "Tue", "Wed", "Thu", "Fri") for m in out[day].values())
    assert not out["tamper"]["trusted"] and out["tamper"]["problems"]
    assert out["keys"] and out["keys"][0]["status"] in ("active", "retired")
