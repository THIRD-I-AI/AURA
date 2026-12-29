"""Lab 5 (BUG-733): requests are logged while the audit process is forked. How often does the log stop for good?   python lab_log.py <requests a second> [seconds]"""
import os
import random
import sys
import tempfile
import threading
import time

if __name__ == "__main__":  # a fresh process imports this file, too
    os.environ.update(AURA_AUDIT_ENABLED="true", AURA_AUDIT_DIR=tempfile.mkdtemp(), AUDIT_POOL_WORKERS="1")
    rate, seconds = float(sys.argv[1]), float(sys.argv[2]) if len(sys.argv) > 2 else 150
    import api_gateway.main  # noqa: E402,F401
    from counterfactual_service import audit_worker  # noqa: E402
    from shared.audit_log import audit_request  # noqa: E402

    took, last = [], [time.monotonic()]


    def requests():
        while True:
            time.sleep(random.expovariate(rate))
            t = time.perf_counter()
            audit_request("GET", "/api/v1/files", 200)
            took.append(time.perf_counter() - t)
            last[0] = time.monotonic()


    threading.Thread(target=requests, daemon=True).start()
    time.sleep(2)
    forks = stopped = 0
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        audit_worker._POOL = None
        pool = audit_worker.get_audit_pool()
        pool.submit(os.getpid).result(30)
        forks += 1
        mark = time.monotonic()
        while last[0] < mark and time.monotonic() - mark < 3 + 10 / rate:
            time.sleep(0.005)
        if last[0] < mark:
            stopped += 1
        for p in list(pool._processes.values()):
            p.kill()
        pool.shutdown(wait=False, cancel_futures=True)
        time.sleep(random.random() * 0.05)
    print(f"RESULT {rate:g} requests a second: {forks} audit processes started, after {stopped} of them the log had stopped; "
          f"one record takes {1000 * sum(sorted(took)[:-max(1, stopped)]) / max(1, len(took) - stopped):.1f} ms", flush=True)
    os._exit(0)
