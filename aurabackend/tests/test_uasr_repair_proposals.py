"""Proposals (ADR-002 phase 2c), end to end against the REAL service app and the real SDK client.

A unit change that arrives in whole units (integer cents) cannot be proved by the batch, so UASR holds the batch and
proposes the repair. These tests follow one proposal through its life: filed once per source however many batches
raise it, approved by a person, applied -- and re-proved -- on the next batch, revoked. Nothing about UASR is mocked
(the same in-process harness as ``test_uasr_heal_modes.py``)."""
from __future__ import annotations

import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "src"))
sys.path.insert(0, str(_REPO / "uasr_sdk" / "examples"))

import vendor_feed_demo as demo  # noqa: E402
from uasr_client import UASRClient  # noqa: E402
from uasr_client.client import UASRAPIError  # noqa: E402

from uasr import repair_proposals, service  # noqa: E402
from uasr.db import get_session_factory  # noqa: E402
from uasr.models import BatchPayload  # noqa: E402


@pytest.fixture(scope="module")
def svc():
    service = demo.InProcessService()
    yield service
    service.shutdown()


def new_client(svc, mode="auto_heal_proven"):
    return UASRClient("http://uasr.local", transport=svc, mode=mode)


def seeded(svc, mode="auto_heal_proven"):
    client, source = new_client(svc, mode), "verify_" + uuid.uuid4().hex[:8] + "_uasr"
    client.baseline(source, demo.BASELINE())
    return client, source


def cents(start: int, seed: int, n: int = 2000):
    """A busy day of the vendor's feed with ``amount`` in integer cents, and the dollars it was."""
    return (demo.vendor_orders(n=n, start=start, seed=seed, cents=True),
            demo.vendor_orders(n=n, start=start, seed=seed))


def only(repairs):
    assert len(repairs) == 1, repairs
    return repairs[0]


# ── filing ──────────────────────────────────────────────────────────────────────────────

def test_a_cents_batch_files_one_proposal_and_each_later_batch_counts_it(svc):
    client, source = seeded(svc)
    sent, _ = cents(5000, 11)
    first = client.heal(source, sent)
    assert first.clean_rows == [] and len(first.quarantined_rows) == 2000 and not first.healed
    proposal = only(first.proposals)
    assert proposal["type"] == "rescale" and proposal["column"] == "amount" and proposal["proof"]["factor"] == 100.0
    assert proposal["status"] == "pending" and proposal["times_seen"] == 1 and proposal["applied"] is False
    assert "warning" not in proposal

    second = client.heal(source, cents(7000, 12)[0])
    again = only(second.proposals)
    assert again["proposal_id"] == proposal["proposal_id"] and again["times_seen"] == 2

    listed = client.proposals(source_id=source)
    assert [p["id"] for p in listed] == [proposal["proposal_id"]]
    assert listed[0]["times_seen"] == 2 and listed[0]["status"] == "pending" and listed[0]["rows_held"] == 2000
    assert listed[0]["repair"] == {"type": "rescale", "column": "amount", "factor": 100.0}


def waiting(client, source):
    return [r for r in client.pending_approvals()["pending"] if r["source_id"] == source]


def test_the_queue_holds_no_guess_beside_a_proposal(svc):
    """BUG-727: the same batch also asked for "Divides 'amount' by 100. The factor is a guess". Approved, that ran on every
    later batch without the proof, without an end and without a record, and it was asked for even after a person had
    turned the repair down."""
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    assert waiting(client, source) == []
    assert only(client.proposals(source_id=source))["effect"] == (
        "Divides 'amount' by 100 in every load that fits the history afterwards.")

    client.reject_proposal(pid, approver="ops@acme.test", reason="that is a euro feed")
    held = client.heal(source, cents(7000, 12)[0])
    assert held.clean_rows == [] and only(held.proposals)["status"] == "rejected"
    assert waiting(client, source) == []


def test_the_queue_still_asks_about_what_no_proposal_covers(svc):
    client, source = seeded(svc)
    sent = [{**row, "qty": row["qty"] * 60} for row in cents(5000, 11)[0]]
    assert [p["column"] for p in client.heal(source, sent).proposals] == ["amount"]
    guess = only(waiting(client, source))
    assert guess["effect"].startswith("Divides 'qty' by 60."), guess["effect"]


def test_each_source_files_its_own_proposal(svc):
    one, source_one = seeded(svc)
    two, source_two = seeded(svc)
    a = only(one.heal(source_one, cents(5000, 11)[0]).proposals)
    b = only(two.heal(source_two, cents(5000, 11)[0]).proposals)
    assert a["proposal_id"] != b["proposal_id"]
    assert [p["id"] for p in one.proposals(source_id=source_one)] == [a["proposal_id"]]


# ── approving ───────────────────────────────────────────────────────────────────────────

def test_an_approved_proposal_is_applied_to_the_next_batch_and_proved_on_it(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]

    decided = client.approve_proposal(pid, approver="ops@acme.test", note="the vendor moved to cents on Thursday")
    assert decided["status"] == "approved" and decided["decided_by"] == "ops@acme.test"

    sent, truth = cents(7000, 12)
    result = client.heal(source, sent)
    assert result.clean_rows == truth and result.quarantined_rows == [] and result.healed  # the dollars, to the cent
    repair = only([r for r in result.repairs if r["applied"]])
    assert (repair["type"], repair["column"]) == ("rescale", "amount")
    assert repair["proof"]["approved"] is True and repair["proof"]["approval"]["proposal_id"] == pid
    assert repair["proof"]["approval"]["decided_by"] == "ops@acme.test"
    assert result.proposals == [] and result.verify().trusted
    assert result.receipt["body"]["proposals"] == [  # and the signed receipt says so too
        {"proposal_id": pid, "type": "rescale", "column": "amount", "status": "approved", "applied": True}]


def test_an_approval_covers_one_source_and_one_repair(svc):
    client, source = seeded(svc)
    other, other_source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    elsewhere = other.heal(other_source, cents(7000, 12)[0])  # the same column, another source
    assert elsewhere.clean_rows == [] and only(elsewhere.proposals)["status"] == "pending"


def test_an_approved_repair_is_not_applied_to_a_batch_that_fits_unscaled(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    dollars = demo.vendor_orders(n=300, start=9000, seed=13)  # the vendor went back to dollars
    result = client.heal(source, dollars)
    assert result.clean_rows == dollars and result.repairs == [] and result.healed


def test_an_approved_repair_is_not_applied_to_a_conversion_the_neighbours_rule_out(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    sent = demo.vendor_orders(n=2000, start=9000, seed=14)  # then a euro feed at 0.8, in cents
    sent = [{**r, "amount": int(round(r["amount"] * 0.8 * 100))} for r in sent]
    result = client.heal(source, sent)
    assert result.clean_rows == [] and not result.healed and not [r for r in result.repairs if r["applied"]]
    assert all(q["row"] == sent[q["index"]] for q in result.quarantined_rows)


def test_a_feed_that_moved_to_a_rate_near_one_is_still_repaired_and_nothing_warns(svc):
    # The limit the quickstart and ADR-002 state, kept here so that they stay true: a batch cannot show it, and only
    # the person who approved knows the currency.
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    euros = [{**r, "amount": round(r["amount"] * 0.97, 2)} for r in demo.vendor_orders(n=2000, start=9000, seed=14)]
    result = client.heal(source, [{**r, "amount": int(round(r["amount"] * 100))} for r in euros])
    assert result.healed and result.alerts == [] and result.clean_rows == euros  # given back as if they were dollars


def test_quarantine_only_never_applies_an_approved_repair(svc):
    client, source = seeded(svc, "quarantine_only")
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    sent, _ = cents(7000, 12)
    result = client.heal(source, sent)
    assert result.clean_rows == [] and [q["row"] for q in result.quarantined_rows] == sent  # nothing changed
    proposal = only(result.proposals)
    assert proposal["proposal_id"] == pid and proposal["status"] == "approved" and proposal["applied"] is False
    assert result.verify().trusted


# ── rejecting and revoking ──────────────────────────────────────────────────────────────

def test_a_rejected_proposal_stays_held_and_can_be_approved_later(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    assert client.reject_proposal(pid, approver="ops@acme.test", reason="that is a euro feed")["status"] == "rejected"

    held = client.heal(source, cents(7000, 12)[0])
    assert held.clean_rows == [] and only(held.proposals)["status"] == "rejected"
    assert client.proposals(source_id=source) == []  # not pending any more
    assert [p["id"] for p in client.proposals(source_id=source, status="rejected")] == [pid]

    assert client.approve_proposal(pid, approver="ops@acme.test")["status"] == "approved"
    sent, truth = cents(9000, 15)
    assert client.heal(source, sent).clean_rows == truth


def test_a_revoked_approval_stops_the_repair_and_returns_the_batch_to_the_queue(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")
    sent, truth = cents(7000, 12)
    assert client.heal(source, sent).clean_rows == truth

    assert client.revoke_proposal(pid, approver="ops@acme.test", reason="the feed changed currency")["status"] == "revoked"
    held = client.heal(source, cents(9000, 16)[0])
    assert held.clean_rows == [] and only(held.proposals)["status"] == "revoked"


@pytest.mark.parametrize("decision", ["rejected", "revoked"])
def test_a_repair_a_person_refused_is_not_applied_even_to_a_batch_whose_digits_prove_it(svc, decision):
    # Integer cents one day, and the next day floats whose digits rule a rate out: UASR used to apply that by itself.
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    if decision == "rejected":
        client.reject_proposal(pid, approver="ops@acme.test", reason="that is a euro feed")
    else:
        client.approve_proposal(pid, approver="ops@acme.test")
        client.revoke_proposal(pid, approver="ops@acme.test", reason="the feed changed currency")

    truth = demo.vendor_orders(n=2000, start=7000, seed=12)
    sent = [{**r, "amount": r["amount"] * 100} for r in truth]
    held = client.heal(source, sent)
    assert held.clean_rows == [] and [q["row"] for q in held.quarantined_rows] == sent
    assert "a person rejected or revoked that repair" in held.quarantined_rows[0]["reason"]
    assert held.receipt["body"]["proposals"] == [
        {"proposal_id": pid, "type": "rescale", "column": "amount", "status": decision, "applied": False}]
    assert held.verify().trusted and client.proposals(source_id=source) == []  # nobody is asked again

    client.approve_proposal(pid, approver="ops@acme.test")  # they changed their mind
    assert client.heal(source, sent).clean_rows == truth


def test_a_batch_that_only_proposes_a_repair_does_not_switch_off_the_columns_other_one(svc):
    # It is in cents, so it says nothing about the x10 that brought the column back before. The canary took it for a
    # failure of the x10 and blocked that for an hour, and then for longer.
    client, source = seeded(svc)

    def heal_tens(start: int, seed: int):
        return client.heal(source, [{**r, "amount": r["amount"] * 10} for r in demo.vendor_orders(n=2000, start=start, seed=seed)])

    assert len(heal_tens(5000, 11).clean_rows) > 1900  # a few tiny amounts read as well unscaled, and are held
    held = client.heal(source, cents(7000, 12)[0])
    assert held.clean_rows == [] and only(held.proposals)["proof"]["factor"] == 100.0
    assert len(heal_tens(9000, 13).clean_rows) > 1900


def test_decisions_are_made_once_and_only_from_the_states_that_allow_them(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    with pytest.raises(UASRAPIError) as exc:
        client.revoke_proposal(pid, approver="ops@acme.test", reason="nothing approved yet")
    assert exc.value.status_code == 409
    client.approve_proposal(pid, approver="ops@acme.test")
    for decide in (lambda: client.approve_proposal(pid, approver="ops@acme.test"),
                   lambda: client.reject_proposal(pid, approver="ops@acme.test", reason="late")):
        with pytest.raises(UASRAPIError) as exc:
            decide()
        assert exc.value.status_code == 409
    with pytest.raises(UASRAPIError) as exc:
        client.approve_proposal("does-not-exist", approver="ops@acme.test")
    assert exc.value.status_code == 404


# ── an approval lapses ──────────────────────────────────────────────────────────────────

def _lapse(svc, proposal_id: str) -> None:
    """Wait until a day after the approval ran out: the approval and the last batch are that much older."""
    async def go():
        async with get_session_factory()() as db:
            p = await repair_proposals.get(db, proposal_id)
            approval = p.decisions[-1]
            waited = approval.expires_at - datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
            p.last_seen_at -= waited
            approval.expires_at -= waited
            await db.commit()
    svc._run(go())


def test_an_approval_lapses_and_the_batch_is_held_and_proposed_again_until_it_is_renewed(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    approved = client.approve_proposal(pid, approver="ops@acme.test", expires_in_days=30)
    assert approved["status"] == "approved"
    expires = datetime.fromisoformat(approved["expires_at"])
    assert timedelta(days=29) < expires - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(days=31)  # the service writes naive UTC
    sent, truth = cents(7000, 12)
    assert client.heal(source, sent).clean_rows == truth  # in force

    _lapse(svc, pid)
    held = client.heal(source, cents(9000, 13)[0])
    assert held.clean_rows == [] and not held.healed
    # Waiting for a person again, so it is pending: a run counts it, the list shows it, and it says whose approval lapsed.
    again = only(held.proposals)
    assert (again["proposal_id"], again["status"], again["decided_by"]) == (pid, "pending", "ops@acme.test")
    assert again["approval_ended"] == "lapsed"
    assert datetime.fromisoformat(again["expires_at"]) < datetime.now(timezone.utc).replace(tzinfo=None)
    assert [p["id"] for p in client.proposals(source_id=source)] == [pid]

    renewed = client.approve_proposal(pid, approver="ops@acme.test")  # the vendor confirmed the unit and currency again
    assert renewed["status"] == "approved"
    sent, truth = cents(11000, 14)
    assert client.heal(source, sent).clean_rows == truth


def test_the_default_expiry_is_a_quarter_and_a_year_is_the_longest(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    for days in (0, 366):
        with pytest.raises(UASRAPIError) as exc:
            client.approve_proposal(pid, approver="ops@acme.test", expires_in_days=days)
        assert exc.value.status_code == 422
    approved = client.approve_proposal(pid, approver="ops@acme.test")
    assert timedelta(days=89) < datetime.fromisoformat(approved["expires_at"]) - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(days=91)


def test_a_revoked_proposal_has_no_expiry(svc):
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")
    assert client.revoke_proposal(pid, approver="ops@acme.test", reason="the feed changed")["expires_at"] is None


def test_a_new_baseline_ends_the_approvals_given_for_the_old_one(svc):
    # The approval was for bringing the feed back to the old baseline. Against another one the same factor can restore
    # another currency, and nobody would have been asked.
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")
    assert client.baseline(source, demo.vendor_orders(1000, 1000, 2))["status"] == "exists"  # kept, and so is the approval
    assert client.baseline(source, demo.BASELINE(), replace=True)["approvals_ended"] == 0  # the same one again
    sent, truth = cents(7000, 12)
    assert client.heal(source, sent).clean_rows == truth

    assert client.baseline(source, demo.vendor_orders(1000, 1000, 2), replace=True)["approvals_ended"] == 1
    held = client.heal(source, cents(9000, 13)[0])
    again = only(held.proposals)
    assert held.clean_rows == [] and (again["proposal_id"], again["status"]) == (pid, "pending")
    assert again["approval_ended"] == "new_baseline" and again["decided_by"] == "ops@acme.test"

    client.approve_proposal(pid, approver="ops@acme.test")  # for the new one
    sent, truth = cents(11000, 14)
    assert client.heal(source, sent).clean_rows == truth


def test_an_approval_read_before_the_baseline_was_replaced_repairs_nothing_after_it(svc):
    # Another instance of the service replaces the baseline between a heal's two steps: reading the approvals, and
    # proving the batch against the baseline.
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]
    client.approve_proposal(pid, approver="ops@acme.test")

    async def read():
        async with get_session_factory()() as db:
            return await repair_proposals.approvals(db, source)

    approvals = svc._run(read())
    assert list(approvals.in_force) == [("rescale", "amount", "100.0")]
    client.baseline(source, demo.vendor_orders(1000, 1000, 2), replace=True)
    rows = cents(7000, 12)[0]
    batch = BatchPayload(source_id=source, columns=list(rows[0]), rows=rows)
    plan = svc._run(service._loop.prove_repairs(
        service._detector.detect(batch), batch, frozenset(), *approvals))
    assert plan.rows == [] and plan.repairs == [] and [p.column for p in plan.proposals] == ["amount"]


# ── the warning an approval cannot silence ───────────────────────────────────────────────

def _narrow_feed(shift: float = 0.0, seed: int = 77, columns=("amount",)):
    """A batch in cents whose amounts, in dollars, sit ``shift`` above the baseline's 100, the same in every column."""
    rnd = random.Random(seed)
    return [{"order_id": 50_000 + i, **dict.fromkeys(columns, int(round(round(rnd.gauss(100 + shift, 8), 2) * 100)))}
            for i in range(2000)]


def _narrow_source(svc, *columns, approve=("amount",)):
    """A source whose baseline is in dollars and whose first batch came in cents: its client, its id, and the ids of
    the proposals that batch raised, of which ``approve`` are approved."""
    client, source = new_client(svc), "verify_" + uuid.uuid4().hex[:8] + "_uasr"
    rnd = random.Random(5)
    client.baseline(source, [{"order_id": i, **dict.fromkeys(columns, round(rnd.gauss(100, 8), 2))} for i in range(1000)])
    raised = {p["column"]: p["proposal_id"] for p in client.heal(source, _narrow_feed(columns=columns)).proposals}
    assert set(raised) == set(columns)
    for column in approve:
        client.approve_proposal(raised[column], approver="ops@acme.test")
    return client, source, raised


def test_an_approved_batch_whose_mean_the_whole_unit_test_would_have_refused_is_applied_with_a_warning(svc):
    client, source, _ = _narrow_source(svc, "amount")

    steady = client.heal(source, _narrow_feed(seed=78))  # the feed as approved: no warning
    assert steady.healed and steady.alerts == []
    assert steady.repairs[0]["proof"]["mean_z"] < 3.0

    moved = client.heal(source, _narrow_feed(shift=1.2, seed=79))  # its mean ~4 standard errors off the baseline's
    assert len(moved.clean_rows) == 2000 and moved.quarantined_rows == []  # the person answered the question: applied
    assert [a["type"] for a in moved.alerts] == ["approval_mean_shift"] and moved.degraded and not moved.healed
    assert "ops@acme.test" in moved.alerts[0]["details"] and "revoke the approval" in moved.alerts[0]["details"]
    assert moved.repairs[0]["proof"]["mean_z"] > 3.0 and moved.reason.startswith("repairs applied, with a warning")
    assert moved.verify().trusted


def test_the_warning_names_every_column_it_is_about(svc):
    both = ("amount", "fee")
    client, source, _ = _narrow_source(svc, *both, approve=both)
    moved = client.heal(source, _narrow_feed(shift=1.2, seed=79, columns=both))
    assert len(moved.clean_rows) == 2000
    warning = only(moved.alerts)
    assert warning["type"] == "approval_mean_shift" and warning["affected_columns"] == ["amount", "fee"]
    assert "column 'amount'" in warning["details"] and "column 'fee'" in warning["details"]


def test_a_dry_run_gives_the_same_warning_and_does_not_say_that_anything_was_repaired(svc):
    client, source, _ = _narrow_source(svc, "amount")
    verdict = client.ingest(source, _narrow_feed(shift=1.2, seed=79))  # /uasr/ingest returns no rows
    warning = only(verdict.alerts)
    assert warning["type"] == "approval_mean_shift" and "rests on the approval of ops@acme.test" in warning["details"]
    assert "was repaired" not in warning["details"]


def test_an_approved_repair_that_another_column_keeps_from_running_comes_back_as_approved(svc):
    # A run counts what still waits for a person. It never heard again of the approved one, and counted it for ever.
    client, source, raised = _narrow_source(svc, "amount", "fee")  # amount is approved, nobody decided on fee
    held = client.heal(source, _narrow_feed(seed=78, columns=("amount", "fee")))
    assert held.clean_rows == [] and {p["column"]: p["status"] for p in held.proposals} == {
        "amount": "approved", "fee": "pending"}
    assert {p["proposal_id"] for p in held.proposals} == set(raised.values()) and held.verify().trusted
    assert [p["column"] for p in held.proposals if p.get("decided_by") == "ops@acme.test"] == ["amount"]
    assert {p["repair"]["column"]: p["times_seen"] for p in client.proposals(source_id=source, status="all")} == {
        "amount": 1, "fee": 2}  # it is not asked for again

    client.reject_proposal(raised["fee"], approver="ops@acme.test", reason="that is another currency")
    held = client.heal(source, _narrow_feed(seed=80, columns=("amount", "fee")))
    assert held.clean_rows == [] and {p["column"]: p["status"] for p in held.proposals} == {
        "amount": "approved", "fee": "rejected"}


def test_the_warning_comes_only_with_a_repair_that_was_applied(svc):
    client, source, _ = _narrow_source(svc, "amount", "fee")  # nobody decided on fee, so amount is not repaired either
    held = client.heal(source, [{**moved, "fee": steady["amount"]} for moved, steady in zip(
        _narrow_feed(shift=1.2, seed=79), _narrow_feed(seed=78))])
    assert held.clean_rows == [] and held.alerts == [] and len(held.proposals) == 2

    client, source, _ = _narrow_source(svc, "amount")
    held = client.heal(source, _narrow_feed(shift=1.2, seed=79), mode="quarantine_only")
    assert held.clean_rows == [] and held.alerts == [] and only(held.proposals)["status"] == "approved"


def test_a_lapsed_approval_is_asked_for_again_on_a_batch_only_the_approval_let_through(svc):
    # It used to be held with nothing proposed, so nobody was asked and the feed stayed stopped.
    client, source, raised = _narrow_source(svc, "amount")
    moved = _narrow_feed(shift=1.2, seed=79)
    assert len(client.heal(source, moved).clean_rows) == 2000
    _lapse(svc, raised["amount"])
    again = only(client.heal(source, moved).proposals)
    assert (again["proposal_id"], again["status"]) == (raised["amount"], "pending") and again["proof"]["mean_z"] > 3.0
    assert "check the currency" in again["warning"]
    listed = only(client.proposals(source_id=source))
    assert listed["warning"] == again["warning"] and listed["summary"].endswith(again["warning"])


def test_an_approval_a_new_baseline_ended_is_asked_for_again_on_a_batch_only_the_approval_let_through(svc):
    client, source, raised = _narrow_source(svc, "amount")
    moved = _narrow_feed(shift=1.2, seed=79)
    assert len(client.heal(source, moved).clean_rows) == 2000
    rnd = random.Random(9)
    client.baseline(source, [{"order_id": i, "amount": round(rnd.gauss(100, 8), 2)} for i in range(1000)], replace=True)
    held = client.heal(source, moved)
    again = only(held.proposals)
    assert held.clean_rows == [] and (again["proposal_id"], again["status"]) == (raised["amount"], "pending")
    assert again["approval_ended"] == "new_baseline" and again["proof"]["mean_z"] > 3.0


def test_a_repair_the_digits_prove_is_not_asked_about_when_another_column_holds_the_batch(svc):
    client, source, _ = _narrow_source(svc, "amount", "fee", approve=())
    dollars = [row["amount"] / 100 for row in _narrow_feed(seed=81)]
    # x10 leaves digits in this column; x100 gives whole cents even in floats.
    rows = [{"order_id": 90_000 + i, "amount": v * 10, "fee": round(v * 100)} for i, v in enumerate(dollars)]
    held = client.heal(source, rows)
    assert held.clean_rows == [] and only(held.proposals)["column"] == "fee"


def test_a_heal_finishes_what_the_ledger_could_not_take(svc, monkeypatch):
    # The approval was saved while the audit ledger was away. The first batch after that is repaired, without a list or
    # a screen having been opened in between.
    client, source = seeded(svc)
    pid = only(client.heal(source, cents(5000, 11)[0]).proposals)["proposal_id"]

    async def refuse(**kwargs):
        raise RuntimeError("the ledger is down")

    with monkeypatch.context() as patch:
        patch.setattr(repair_proposals.audit_ledger, "append_audit_with_retry", refuse)
        with pytest.raises(UASRAPIError) as exc:
            client.approve_proposal(pid, approver="ops@acme.test")
        assert exc.value.status_code == 503
    sent, truth = cents(7000, 12)
    assert client.heal(source, sent).clean_rows == truth
