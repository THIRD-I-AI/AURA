"""Lab 4 (BUG-733): a real gateway set up like the live server. How long does it take to start, how much memory does it need at rest and
during audits, and do the certificates of a job from the Counterfactuals screen, an own-file audit and the examples have all their methods?"""
import glob
import io
import os
import random
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

D = tempfile.mkdtemp()
lite = "sqlite+aiosqlite:///"
env = {**os.environ, "SECRET_KEY": secrets.token_hex(32), "AURA_JWT_ENABLED": "true", "AURA_AUTH_MODE": "password", "AURA_AUDIT_ENABLED": "true",
       "GATEWAY_DATABASE_URL": f"{lite}{D}/g.db", "AURA_LEDGER_DATABASE_URL": f"{lite}{D}/l.db", "AURA_LEDGER_DB_URL": f"{lite}{D}/l.db",
       "METADATA_DATABASE_URL": f"{lite}{D}/m.db", "AURA_AUDIT_DIR": f"{D}/audit", "AURA_ARTIFACT_DIR": f"{D}/art", "AURA_SIGNING_KEY_DIR": f"{D}/keys",
       "AURA_WEBHOOK_DIR": f"{D}/hooks", "AURA_UPLOADS_ROOT": f"{D}/up", "AURA_PIPELINE_OUTPUT_ROOT": f"{D}/out", "LOG_FILE": f"{D}/logs/gateway.log",
       "AUDIT_POOL_WORKERS": "1", "AURA_DISABLED_ROUTERS": "agent,approvals,evolution,synthetic", "AURA_RATE_LIMIT_ENABLED": "false",
       "CORS_ALLOWED_ORIGINS": "https://example.test"}


def pss(pid):
    try:
        for line in open(f"/proc/{pid}/smaps_rollup"):
            if line.startswith("Pss:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def children(pid):
    out = []
    for t in glob.glob(f"/proc/{pid}/task/*/children"):
        try:
            for c in open(t).read().split():
                out += [int(c), *children(int(c))]
        except OSError:
            pass
    return out


t0 = time.monotonic()
gw = subprocess.Popen(["uvicorn", "api_gateway.main:app", "--host", "127.0.0.1", "--port", "8000", "--workers", "1", "--ws-max-size", "1048576",
                       "--ws-max-queue", "8"], env=env, stdout=open(f"{D}/gw.out", "w"), stderr=subprocess.STDOUT)
web = httpx.Client(base_url="http://127.0.0.1:8000", timeout=60)
while True:
    try:
        if web.get("/health").status_code == 200:
            break
    except httpx.HTTPError:
        pass
    if gw.poll() is not None or time.monotonic() - t0 > 180:
        sys.exit("the gateway did not start:\n" + open(f"{D}/gw.out").read()[-3000:])
    time.sleep(0.2)
print(f"RESULT started in {time.monotonic() - t0:.1f} s", flush=True)
mail, word = "lab@example.test", secrets.token_urlsafe(12)
web.post("/api/v1/auth/register", json={"email": mail, "password": word, "name": "Lab"}).raise_for_status()
web.headers["Authorization"] = "Bearer " + web.post("/api/v1/auth/token", json={"email": mail, "password": word}).json()["access_token"]
for path in ("/api/v1/files", "/api/v1/dashboards", "/api/v1/saved-queries", "/api/v1/counterfactual/info", "/api/v1/counterfactual/demo/scenarios"):
    print("  ", path, web.get(path).status_code)
time.sleep(3)
print(f"RESULT at rest: {pss(gw.pid):.0f} MB, {len(os.listdir(f'/proc/{gw.pid}/task'))} threads", flush=True)
peak = {}


def watch():
    while True:
        kids = [pss(c) for c in children(gw.pid)]
        peak["gateway"] = max(peak.get("gateway", 0), pss(gw.pid))
        peak["audit"] = max([peak.get("audit", 0), *kids])
        peak["both"] = max(peak.get("both", 0), pss(gw.pid) + sum(kids))
        time.sleep(0.2)


threading.Thread(target=watch, daemon=True).start()
rng = random.Random(1)
buf = io.StringIO("")
buf.write("age,income,trained,sales\n")
for _ in range(2000):
    age, income = rng.gauss(40, 10), rng.gauss(50, 12)
    trained = int(rng.random() < 1 / (1 + 2.718281828 ** (-(age - 40) / 10)))
    buf.write(f"{age:.1f},{income:.1f},{trained},{5 * trained + 0.4 * age + 0.2 * income + rng.gauss(0, 3):.3f}\n")
up = web.post("/api/v1/upload", files={"file": ("own.csv", buf.getvalue(), "text/csv")})
print("   upload", up.status_code)


def follow(what, answer):
    if answer.status_code != 200:
        print("RESULT", what, answer.status_code, answer.text[:300], flush=True)
        return
    t, job = time.monotonic(), answer.json()["job_id"]
    slowest = 0.0
    while True:
        s = time.monotonic()
        state = web.get(f"/api/v1/counterfactual/jobs/{job}").json()
        slowest = max(slowest, time.monotonic() - s)
        if state["state"] not in ("queued", "running") or time.monotonic() - t > 300:
            break
        time.sleep(0.5)
    art = state.get("artifact") or {}
    checked = web.get(f"/api/v1/counterfactual/artifacts/{art.get('audit_record_hash')}/verify").json() if art else {}
    print(f"RESULT {what}: {state['state']} after {time.monotonic() - t:.1f} s, slowest answer of the gateway meanwhile {slowest * 1000:.0f} ms, verified {checked.get('verified')};",
          [(e["method"], (e.get("error") or "ok")[:60]) for e in art.get("estimates", [])], state.get("error") or "",
          "| peak so far:", {k: round(v) for k, v in peak.items()}, flush=True)


ask = {"question": "q", "treatment": {"column": "trained", "actual": 1.0, "counterfactual": 0.0},
       "outcome": {"column": "sales", "agg": "sum", "window": ["2025-01-01", "2025-12-31"]},
       "dag": {"edges": [["age", "trained"], ["age", "sales"], ["trained", "sales"]]}, "dataset": {"source_id": "uploaded_file:own.csv"}, "audience": "operator"}
own = {"uploaded_file": "own.csv", "treatment": "trained", "outcome": "sales", "confounders": ["age", "income"]}
follow("a job from the Counterfactuals screen", web.post("/api/v1/counterfactual/jobs", json=ask))
follow("an own-file audit", web.post("/api/v1/counterfactual/audit", json=own))
for s in web.get("/api/v1/counterfactual/demo/scenarios").json()["scenarios"]:
    follow(s["id"], web.post(f"/api/v1/counterfactual/demo/{s['id']}"))
follow("an own-file audit again", web.post("/api/v1/counterfactual/audit", json=own))
time.sleep(1)
print(f"RESULT gateway afterwards: {pss(gw.pid):.0f} MB, its processes: {[round(pss(c)) for c in children(gw.pid)]} MB", flush=True)
sys.path.insert(0, os.getcwd())
os.environ.update(AURA_AUDIT_DIR=f"{D}/audit")
from shared.audit_log import verify_chain  # noqa: E402
for f in Path(f"{D}/audit").glob("audit-*.jsonl"):
    r = verify_chain(f)
    print("RESULT the day's log:", r["lines"], "records, failures", r["failures"][:3], "audits sealed:", open(f).read().count('"counterfactual_audit"'), flush=True)
print("RESULT lines in the gateway's log file:", sum(1 for _ in open(f"{D}/logs/gateway.log")), "| warnings and errors on stdout:",
      [x.strip()[:200] for x in open(f"{D}/gw.out") if "ERROR" in x or "Traceback" in x or "WARNING" in x][:8], datetime.now(timezone.utc).isoformat()[:19], flush=True)
gw.terminate()
os._exit(0)
