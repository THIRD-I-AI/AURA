"""
S43 live smoke test — run against the RUNNING prod compose (Postgres-backed),
NOT part of the default pytest suite (it drives the live stack over HTTP and
needs real LLM keys for the chat step).

Bring the stack up first, then run:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
    # wait until the gateway is healthy, then:
    AURA_BASE=http://localhost python aurabackend/tests/smoke_postgres.py --keep made.json
    # replace every container (the volumes stay), then look for what was made:
    docker compose -f docker-compose.yml -f docker-compose.prod.yml down
    docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
    AURA_BASE=http://localhost python aurabackend/tests/smoke_postgres.py --kept made.json

Proves, on Postgres: register/login (password mode, JWT), upload into the
caller's per-tenant dir (S42) on the durable volume and unseen by a second
tenant, an audit of an uploaded file ending in a signed certificate, a batch
repaired by UASR with a signed receipt, an ETL job, and chat -> SQL over that
upload.
`--kept` proves that all of it survived. Exit 0 + "SMOKE OK" on success;
non-zero + "SMOKE FAILED: ..." on any failure. The chat
step requires GEMINI_API_KEY/GROQ_API_KEY set in the stack's .env; pass
--skip-chat to validate the rest (no LLM key needed).
"""
import io
import json
import os
import random
import sys
import time
from pathlib import Path

import requests

BASE = os.getenv("AURA_BASE", "http://localhost:8000")
V1 = f"{BASE}/api/v1"
SKIP_CHAT = "--skip-chat" in sys.argv
GOOD_ROWS = [{"id": i, "amount": round(10 + i * 0.37, 2)} for i in range(1, 21)]


def call(method: str, path: str, **kw) -> dict:
    resp = requests.request(method, f"{V1}{path}", timeout=60, **kw)
    if not resp.ok:
        raise RuntimeError(f"{method} {path} answered {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def sign_in(email: str, pw: str) -> dict:
    tok = call("POST", "/auth/token", json={"email": email, "password": pw})["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def new_account(pw: str) -> tuple:
    email = f"smoke_{os.urandom(4).hex()}@aura.test"
    call("POST", "/auth/register", json={"name": "Smoke", "email": email, "password": pw})
    return email, sign_in(email, pw)


def audited(headers: dict) -> str:
    """Audit an uploaded file for a gap it was made with; the hash of the signed certificate."""
    rnd = random.Random(3)
    lines = ["age,flagged,approved"]
    for _ in range(600):
        age = rnd.randint(20, 70)
        flagged = int(rnd.random() < 0.3 + 0.004 * (70 - age))
        lines.append(f"{age},{flagged},{int(rnd.random() < 0.7 - 0.25 * flagged)}")
    call("POST", "/upload", files={"file": ("loans.csv", io.BytesIO("\n".join(lines).encode()), "text/csv")}, headers=headers)
    question = {"uploaded_file": "loans.csv", "treatment": "flagged", "outcome": "approved", "confounders": ["age"]}
    job = call("POST", "/counterfactual/audit", json=question, headers=headers)["job_id"]
    started, audit = time.time(), {"state": "queued"}
    while audit["state"] in ("queued", "running") and time.time() - started < 300:
        time.sleep(1)
        audit = call("GET", f"/counterfactual/jobs/{job}", headers=headers)
    assert audit["state"] == "succeeded", f"the audit is {audit['state']} after {time.time() - started:.0f} s: {audit.get('error')}"
    failed = {e["method"]: e["error"] for e in audit["artifact"]["estimates"] if e["error"]}
    assert not failed, f"estimates that did not run: {failed}"
    return audit["artifact"]["audit_record_hash"]


def check_kept(made: dict) -> None:
    headers = sign_in(made["email"], made["password"])
    files = [f["filename"] for f in call("GET", "/files", headers=headers)["files"]]
    assert sorted(files) == ["big.csv", "loans.csv", "smoke.csv"], f"uploaded files are gone: {files}"
    output = requests.get(f"{V1}/etl/download/smoke_out.csv", headers=headers, timeout=60)
    assert output.text.split() == ["region,revenue", "North,100", "South,200"], f"an ETL job's output is gone: {output.text[:300]}"
    check = call("GET", f"/counterfactual/artifacts/{made['certificate']}/verify", headers=headers)
    assert check["verified"], f"the certificate no longer verifies: {check}"
    keys = [k["kid"] for k in call("GET", "/uasr/receipts/keys", headers=headers)["keys"]]
    assert made["receipt_key"] in keys, "the key that signed the heal receipt is gone"
    baseline = {"source_id": "smoke", "rows": GOOD_ROWS, "only_if_absent": True}
    status = call("POST", "/uasr/baseline", json=baseline, headers=headers)["status"]
    assert status == "exists", f"UASR forgot the baseline: {status}"
    print("SMOKE OK: the account, the files, the ETL output, the certificate, the receipt key and the baseline are still there")


def main() -> None:
    pw = "supersafe123"

    # 1. register + login (password mode → a real JWT, the gate S42 isolation needs)
    email, headers = new_account(pw)

    # 2. upload a CSV → lands in this tenant's dir on the durable volume; metadata in Postgres
    csv = b"region,revenue\nNorth,100\nSouth,200\n"
    call("POST", "/upload", files={"file": ("smoke.csv", io.BytesIO(csv), "text/csv")}, headers=headers)
    listed = call("GET", "/files", headers=headers)
    assert any(f["filename"] == "smoke.csv" for f in listed.get("files", [])), (
        f"upload not listed back: {listed}"
    )
    # just under the gateway's limit: the web server in front refused anything over 1 MB (BUG-676)
    big = b"n,note\n" + b"".join(b"%d,%s\n" % (n, b"x" * 90) for n in range(240_000))
    call("POST", "/upload", files={"file": ("big.csv", io.BytesIO(big), "text/csv")}, headers=headers)
    others = call("GET", "/files", headers=new_account(pw)[1])["files"]
    assert others == [], f"a second tenant sees files that are not its own: {others}"

    # 3. an audit with its signed certificate, and a batch healed by UASR with its signed receipt
    certificate = audited(headers)
    call("POST", "/uasr/baseline", json={"source_id": "smoke", "rows": GOOD_ROWS}, headers=headers)
    as_text = [{**row, "amount": str(row["amount"])} for row in GOOD_ROWS]
    healed = call("POST", "/uasr/heal", json={"source_id": "smoke", "rows": as_text}, headers=headers)
    assert healed["rows"] == GOOD_ROWS, f"amounts sent as text did not come back as numbers: {healed}"
    assert healed["receipt"], f"no receipt: {healed.get('receipt_error')}"
    job = {"name": "smoke", "source_file": "smoke.csv", "destination_filename": "smoke_out", "destination_format": "csv"}
    written = call("POST", "/etl/execute", json=job, headers=headers)
    assert written["status"] == "success", f"the ETL job failed: {written}"
    if "--keep" in sys.argv:
        made = {"email": email, "password": pw, "certificate": certificate, "receipt_key": healed["receipt"]["kid"]}
        Path(sys.argv[sys.argv.index("--keep") + 1]).write_text(json.dumps(made), encoding="utf-8")

    if SKIP_CHAT:
        print("SMOKE OK (auth, upload, audit, heal with receipt on Postgres; chat skipped via --skip-chat)")
        return

    # 4. chat → SQL over that upload (needs a real LLM key in the stack)
    chat = requests.post(
        f"{V1}/chat",
        json={"message": "total revenue by region", "session_id": "smoke"},
        headers=headers,
        timeout=120,
    ).json()
    assert chat.get("status") == "Success", f"chat failed: {chat.get('error_message')}"
    print("SMOKE OK: register/login, upload, audit, heal with receipt and chat all green on Postgres")


if __name__ == "__main__":
    try:
        if "--kept" in sys.argv:
            check_kept(json.loads(Path(sys.argv[sys.argv.index("--kept") + 1]).read_text(encoding="utf-8")))
        else:
            main()
    except Exception as exc:  # noqa: BLE001 — smoke script: any failure is a fail
        print(f"SMOKE FAILED: {exc}")
        sys.exit(1)
