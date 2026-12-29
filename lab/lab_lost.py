"""BUG-737: are requests lost after the first audit?  python lab_lost.py <aurabackend>
The gateway as on the live server, behind Caddy as on the live server; one example audit, then a minute of ordinary requests."""
import concurrent.futures as cf, json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request
if __name__ == "__main__":
    data = tempfile.mkdtemp()
    db = {k: f"sqlite+aiosqlite:///{data}/{n}.db" for k, n in (("GATEWAY_DATABASE_URL", "gateway"), ("METADATA_DATABASE_URL", "metadata"), ("AURA_LEDGER_DATABASE_URL", "ledger"))}
    env = {**os.environ, **db, "AURA_AUTH_MODE": "password", "AURA_JWT_ENABLED": "true", "SECRET_KEY": "lab-only-" + "x" * 40, "AUDIT_POOL_WORKERS": "1", "AURA_RATE_LIMIT_ENABLED": "false", "AURA_UPLOADS_ROOT": f"{data}/uploads", "AURA_AUDIT_DIR": f"{data}/audit", "AURA_SIGNING_KEY_DIR": f"{data}/keys"}
    subprocess.Popen([sys.executable, "-m", "uvicorn", "api_gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--ws-max-size", "1048576", "--ws-max-queue", "8"],
                     cwd=sys.argv[1], env=env, stdout=open("gateway.log", "w"), stderr=subprocess.STDOUT)
    open("Caddyfile", "w").write(":8080 {\n\thandle /api/* {\n\t\treverse_proxy 127.0.0.1:8000\n\t}\n\thandle /health {\n\t\treverse_proxy 127.0.0.1:8000\n\t}\n}\n")
    subprocess.run(["docker", "run", "-d", "--network", "host", "-v", f"{os.getcwd()}/Caddyfile:/etc/caddy/Caddyfile", "caddy:2-alpine"], check=True)
    token = None

    def ask(method, path, body=None, wait=20):
        r = urllib.request.Request("http://127.0.0.1:8080" + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        t = time.time()
        try:
            with urllib.request.urlopen(r, timeout=wait) as x: return x.status, json.loads(x.read() or b"null"), time.time() - t
        except urllib.error.HTTPError as e: return e.code, None, time.time() - t
        except Exception as e: return type(e).__name__, None, time.time() - t

    t0 = time.time()
    while ask("GET", "/health")[0] != 200:
        assert time.time() - t0 < 240, "the gateway did not start"
        time.sleep(1)
    print(f"up after {time.time() - t0:.0f} s", flush=True)
    who = {"email": "lab@example.com", "password": "lab-password-1", "name": "Lab"}
    ask("POST", "/api/v1/auth/register", who); s, got, _ = ask("POST", "/api/v1/auth/token", who); token = (got or {}).get("access_token")
    assert token, f"no sign-in ({s})"
    with cf.ThreadPoolExecutor(40) as many:
        def at_once(n): return [f.result() for f in [many.submit(ask, "GET", "/health") for _ in range(n)]]

        def minute(name, seconds):
            asked, start = [], time.time()
            while time.time() - start < seconds:
                at = time.strftime("%H:%M:%S")
                asked += [(at, "GET /health", many.submit(ask, "GET", "/health")), (at, "GET /health", many.submit(ask, "GET", "/health")),
                          (at, "POST /etl/preview-source", many.submit(ask, "POST", "/api/v1/etl/preview-source", {"source_file": "x.csv", "limit": "abc"}))]
                time.sleep(1.5)
            answers = [(at, what, f.result()) for at, what, f in asked]
            bad = [(at, what, r[0], round(r[2], 1)) for at, what, r in answers if r[0] not in (200, 400) or r[2] > 5]
            for b in bad: print("   lost:", *b, flush=True)
            print(f"RESULT {name}: {len(answers)} requests, {len(bad)} got no answer; the slowest of the others took {max(r[2] for _, _, r in answers if r[0] in (200, 400)):.2f} s", flush=True)

        minute("before the first audit", 20)
        at_once(6)
        s, job, took = ask("POST", "/api/v1/counterfactual/demo/compas_recidivism")
        assert s == 200, f"the audit was refused: {s}"
        t = time.time()
        while job and (state := (ask("GET", f"/api/v1/counterfactual/jobs/{job['job_id']}")[1] or {}).get("state")) in ("queued", "running", None) and time.time() - t < 200: time.sleep(1)
        print(f"audit {state} after {time.time() - t:.0f} s", flush=True)
        print(subprocess.run("ss -tnp '( sport = :8000 )' | cut -c1-200", shell=True, capture_output=True, text=True).stdout, flush=True)
        for n in (1, 2):
            time.sleep(8)  # longer than the 5 seconds after which the gateway closes a connection that nobody uses
            got = at_once(12)
            print(f"RESULT {n}. burst of 12 at once after the first audit: {sum(r[0] != 200 for r in got)} got no answer", flush=True)
        minute("after the first audit", 30)
    os._exit(0)
