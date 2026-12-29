"""Lab 6 (BUG-733): requests are logged while the chat's cross-check runs in a forked process for 0.5 s. How long does a request wait for the log?"""
import os
import random
import tempfile
import threading
import time

os.environ.update(AURA_AUDIT_ENABLED="true", AURA_AUDIT_DIR=tempfile.mkdtemp())
import api_gateway.main  # noqa: E402,F401
from agents import dpc_verifier  # noqa: E402
from shared.audit_log import audit_request  # noqa: E402

took = []


def requests():
    while True:
        time.sleep(random.expovariate(100))
        t = time.perf_counter()
        audit_request("GET", "/api/v1/files", 200)
        took.append(time.perf_counter() - t)


threading.Thread(target=requests, daemon=True).start()
time.sleep(1)
end, checks = time.monotonic() + 90, 0
while time.monotonic() < end:
    dpc_verifier._run_in_capped_child(lambda: time.sleep(0.5) or 1, 10)
    checks += 1
print(f"RESULT {checks} cross-checks, {len(took)} requests, waiting over 0.3 s: {sum(t > 0.3 for t in took)}, longest {max(took):.3f} s", flush=True)
os._exit(0)
