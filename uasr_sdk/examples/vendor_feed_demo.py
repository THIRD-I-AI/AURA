"""A two-minute demo of UASR on a messy third-party vendor feed.

    python uasr_sdk/examples/vendor_feed_demo.py                      # in-process: no server, no network
    python uasr_sdk/examples/vendor_feed_demo.py --url https://HOST/api/v1 --api-key TOKEN

The story: a partner sends you an orders feed every day. On Monday it is clean and becomes the baseline.
Over the week the format drifts -- a renamed column, quantities sent as text with a few unparseable
cells, repeated order ids, and on Thursday the amount switching to integer cents (a 2,000-order day: big
enough for the batch to pin the scale down at x100). Each drop is sent twice, once to a source in
``quarantine_only`` mode and once to a source in ``auto_heal_proven`` mode, and every heal comes back with
a signed receipt that is verified offline.

Reading the result: UASR changes data only when the batch itself *proves* the repair (a rename whose
values match the baseline column, a lossless retype). Anything it cannot prove is held back, as sent,
with the reason in plain English; it does not guess.

Integer cents are the case a batch cannot prove: every whole number is a valid amount, and a currency
conversion rounded to whole units looks the same. So on Thursday both sources hold the batch as sent and the
repair is *proposed*, once per source however many batches raise it. A person approves the one for the
``auto_heal_proven`` source. On Friday, another cents batch, that source applies the repair (the dollars come
back, after the batch has proved the scale again on its own); the ``quarantine_only`` source never changes
anything, so it holds Friday's batch as sent and its proposal stays proposed.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional

import httpx

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "uasr_sdk" / "src"))

from uasr_client import UASRClient  # noqa: E402

SKUS = ["WID-100", "WID-200", "GAD-300", "GAD-400", "TOOL-500", "TOOL-600"]
STATUSES = ["shipped", "pending", "returned", "shipped", "shipped"]


# ── the feed ────────────────────────────────────────────────────────────────────────────

def vendor_orders(n: int, start: int, seed: int, *, rename: bool = False, stringify: bool = False,
                  cents: bool = False, bad: int = 0, dup: int = 0) -> List[Dict[str, Any]]:
    """``n`` orders from the partner. The flags are the ways their feed drifts."""
    rng = random.Random(seed)
    rows = []
    for i in range(n):
        amount = round(rng.lognormvariate(3.6, 0.6), 2)
        qty = rng.randint(1, 9)
        row = {"order_id": start + i, "customer_id": f"C{rng.randint(1, 400):04d}", "sku": rng.choice(SKUS),
               "qty": qty, "amount": int(round(amount * 100)) if cents else amount, "status": rng.choice(STATUSES)}
        if stringify:
            row["qty"] = str(qty)
        if rename:
            row["order_total"] = row.pop("amount")
        rows.append(row)
    for k in range(bad):
        rows[3 + k * 7]["qty"] = rng.choice(["N/A", "three", "--"])
    for k in range(dup):
        rows[10 + k * 5]["order_id"] = rows[2 + k * 5]["order_id"]
    return rows


BASELINE = lambda: vendor_orders(1000, 1000, 1)  # noqa: E731  Monday's known-good history: a thousand orders

DROPS = [
    ("Mon", "a clean drop, same format as the baseline", dict(n=120, start=2000, seed=2)),
    ("Tue", "amount renamed to order_total, qty sent as text, 4 cells unparseable",
     dict(n=120, start=2120, seed=3, rename=True, stringify=True, bad=4)),
    ("Wed", "column name back to amount, qty still text, 3 repeated order ids",
     dict(n=120, start=2240, seed=4, stringify=True, dup=3)),
    ("Thu", "amount now in integer cents, a busy day of 2,000 orders",
     dict(n=2000, start=2360, seed=5, cents=True)),
    ("Fri", "amount still in integer cents, another busy day of 2,000 orders",
     dict(n=2000, start=4360, seed=6, cents=True)),
]


# ── the service, in this process ────────────────────────────────────────────────────────

class InProcessService(httpx.BaseTransport):
    """The real UASR service app run on its own event loop thread, so the demo needs no server. Keys,
    ledger and metadata live in a temp folder that is removed afterwards."""

    _ENV = ("LOG_LEVEL", "AURA_RECEIPT_KEY_DIR", "AURA_LEDGER_DATABASE_URL")

    def __init__(self) -> None:
        self._closed = False
        self._saved_env = {k: os.environ.get(k) for k in self._ENV}
        os.environ.setdefault("LOG_LEVEL", "error")  # the service logs every request; the demo prints its own story
        self._tmp = tempfile.TemporaryDirectory(prefix="uasr_demo_")
        tmp = self._tmp.name.replace(os.sep, "/")
        os.environ["AURA_RECEIPT_KEY_DIR"] = f"{tmp}/keys"
        os.environ["AURA_LEDGER_DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp}/ledger.db"
        sys.path.insert(0, str(REPO / "aurabackend"))
        import metadata_store.db as metadata_db
        self._metadata_db = metadata_db
        self._saved_db = (metadata_db.DATABASE_URL, metadata_db._engine, metadata_db._session_factory)
        metadata_db.DATABASE_URL = f"sqlite+aiosqlite:///{tmp}/uasr.db"
        metadata_db._engine = None
        metadata_db._session_factory = None
        from shared import receipt_keys
        self._receipt_keys = receipt_keys
        receipt_keys._default = None
        from shared import audit_ledger
        self._ledger = audit_ledger
        audit_ledger._engine = None
        audit_ledger._session_factory = None
        audit_ledger._schema_initialized = False
        from uasr import service
        from uasr.db import init_uasr_db

        self._saved_levels = [(log, log.level) for log in (logging.getLogger(), *logging.getLogger().handlers)]
        for log, _ in self._saved_levels:
            log.setLevel(logging.CRITICAL)
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._asgi = httpx.ASGITransport(app=service.app)
        self._run(init_uasr_db())

    def _run(self, coro, timeout: float = 300.0):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def go() -> httpx.Response:
            inner = httpx.Request(request.method, request.url, headers=request.headers, content=request.read())
            response = await self._asgi.handle_async_request(inner)
            body = await response.aread()
            return httpx.Response(response.status_code, headers=response.headers, content=body, request=request)

        return self._run(go())

    def close(self) -> None:
        """Called by every httpx client that uses this transport when it closes. The service is shared
        by all of them, so this does nothing; ``shutdown`` ends it."""

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True

        async def dispose() -> None:
            if self._metadata_db._engine is not None:
                await self._metadata_db._engine.dispose()
            await self._ledger.close_database()

        self._run(dispose())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._tmp.cleanup()
        for log, level in self._saved_levels:
            log.setLevel(level)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        (self._metadata_db.DATABASE_URL, self._metadata_db._engine,
         self._metadata_db._session_factory) = self._saved_db
        self._receipt_keys._default = None


# ── the run ─────────────────────────────────────────────────────────────────────────────

APPROVER = "ops@acme.test"  # who reads Thursday's proposal and approves it


def _describe(result) -> Dict[str, Any]:
    applied = [f"{r['type']}({r['column']})" for r in result.repairs if r["applied"]]
    proposed = [f"{r['type']}({r['column']})" for r in result.repairs if not r["applied"]]
    reasons = sorted({q["reason"] for q in result.quarantined_rows})
    rolled_back = [f"{w['type']}({w['column']})" for w in result.receipt["body"]["canary"]["rolled_back"]]
    check = result.verify()
    return {"clean": len(result.clean_rows), "held": len(result.quarantined_rows), "applied": applied,
            "proposed": proposed, "alerts": [a.get("type") for a in result.alerts], "reasons": reasons,
            "healed": result.healed, "receipt_trusted": bool(check), "kid": check.kid,
            "receipt_id": result.receipt["body"]["receipt_id"], "baselined": result.baselined, "rolled_back": rolled_back,
            "reason": result.reason}


def run_demo(url: str, api_key: Optional[str] = None, transport: Optional[httpx.BaseTransport] = None,
             quiet: bool = False, tag: Optional[str] = None) -> Dict[str, Any]:
    """Run the week against ``url``; returns what each mode did on each day, and the proposals approved on the way."""
    tag = tag or uuid.uuid4().hex[:8]
    say = (lambda *a, **k: None) if quiet else print
    clients = {mode: UASRClient(url, api_key=api_key, transport=transport, mode=mode)
               for mode in ("quarantine_only", "auto_heal_proven")}
    sources = {"quarantine_only": f"verify_{tag}_uasr", "auto_heal_proven": f"verify_{uuid.uuid4().hex[:8]}_uasr"}
    outcome: Dict[str, Any] = {"sources": sources, "proposals": []}
    kept: Dict[str, Any] = {}
    for mode, client in clients.items():
        client.baseline(sources[mode], BASELINE())
    for day, story, spec in DROPS:
        if day == "Fri":  # Thursday's batch was held and its repair proposed: someone who knows the vendor approves it
            for proposal in kept[("Thu", "auto_heal_proven")].proposals:
                decided = clients["auto_heal_proven"].approve_proposal(
                    proposal["proposal_id"], approver=APPROVER, note="the vendor moved to integer cents on Thursday")
                outcome["proposals"].append(decided)
                repair = decided["repair"]
                say(f"\n{decided['decided_by']} approved proposal {decided['id']}: {repair['type']}({repair['column']}) "
                    f"x{repair['factor']:g} on the auto_heal_proven source")
        rows = vendor_orders(**spec)
        say(f"\n{day}  {story}  ({len(rows)} rows)")
        outcome[day] = {}
        for mode, client in clients.items():
            result = client.heal(sources[mode], rows)
            info = _describe(result)
            kept[(day, mode)] = result
            outcome[day][mode] = info
            repairs = ("applied " + ", ".join(info["applied"])) if info["applied"] else (
                "proposed " + ", ".join(info["proposed"]) if info["proposed"] else "no repairs")
            say(f"  {mode:17s} clean {info['clean']:3d}  held {info['held']:3d}  {repairs}"
                + (f"  alerts: {', '.join(info['alerts'])}" if info["alerts"] else "")
                + (f"  ROLLED BACK by the canary: {', '.join(info['rolled_back'])}" if info["rolled_back"] else "")
                + f"  | receipt {info['receipt_id'][-6:]} signed by {info['kid'][:8]}: "
                + ("verified" if info["receipt_trusted"] else "NOT TRUSTED"))
            for reason in info["reasons"][:2]:
                say(f"      held: {reason[:150]}")
            if not info["reasons"] and info["reason"] and not info["healed"]:
                say(f"      why: {info['reason'][:150]}")
    # a receipt is worth only what it refuses: change one value and it no longer verifies
    last = kept[("Tue", "auto_heal_proven")]
    forged = [dict(r) for r in last.clean_rows]
    if forged:
        forged[0]["qty"] = 999
    check = clients["auto_heal_proven"]._verify_receipt(last.receipt, last.sent_rows, forged, last.quarantined_rows)
    outcome["tamper"] = {"trusted": bool(check), "problems": check.problems}
    say("\nChange one returned value and the receipt refuses it: " + ("; ".join(check.problems) or "NOT CAUGHT"))
    keys = clients["auto_heal_proven"].public_keys(refresh=True)
    outcome["keys"] = keys
    say("Signing keys: " + ", ".join(f"{k['kid'][:8]} ({k['status']}, since {k['created_at']})" for k in keys))
    for client in clients.values():
        client.close()
    return outcome


def main() -> NoReturn:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", help="a live AURA API base, e.g. https://HOST/api/v1 (default: in-process)")
    parser.add_argument("--api-key", default=os.environ.get("AURA_TOKEN"), help="bearer token for --url")
    args = parser.parse_args()
    service = None if args.url else InProcessService()
    try:
        outcome = run_demo(args.url or "http://uasr.local", args.api_key, transport=service)
    finally:
        if service is not None:
            service.shutdown()
    ok = all(m["receipt_trusted"] for d in DROPS for m in outcome[d[0]].values()) and not outcome["tamper"]["trusted"]
    print("\nAll receipts verified; tampering was caught." if ok else "\nA receipt did not verify.")
    sys.stdout.flush()
    os._exit(0 if ok else 1)  # the service's database threads are not daemons


if __name__ == "__main__":
    main()
