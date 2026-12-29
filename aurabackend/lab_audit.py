"""Lab 2 (BUG-733): the audit process forked or started fresh: does it hang after the gateway used OpenMP itself, how long does it
take, and how much memory do both need together?   python lab_audit.py fork|fix|spawn  [parentfirst]"""
import glob
import multiprocessing
import os
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, TimeoutError

how, parent_first = sys.argv[1], "parentfirst" in sys.argv


def pss_mb(pid):
    try:
        for line in open(f"/proc/{pid}/smaps_rollup"):
            if line.startswith("Pss:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def children(pid):
    out = []
    for task in glob.glob(f"/proc/{pid}/task/*/children"):
        try:
            for c in open(task).read().split():
                out += [int(c), *children(int(c))]
        except OSError:
            pass
    return out


def main():
    if how == "fix":
        import shared.forking  # noqa: F401
    import api_gateway.main  # noqa: F401
    from counterfactual_service.audit_worker import run_demo_subprocess
    print("gateway alone:", round(pss_mb(os.getpid())), "MB; threads", len(os.listdir("/proc/self/task")), flush=True)
    peak = {"all": 0.0, "child": 0.0}

    def watch():
        while True:
            kids = [pss_mb(c) for c in children(os.getpid())]
            peak["all"] = max(peak["all"], pss_mb(os.getpid()) + sum(kids))
            peak["child"] = max([peak["child"], *kids])
            time.sleep(0.2)
    threading.Thread(target=watch, daemon=True).start()
    if parent_first:
        from counterfactual_service.demo_scenarios import list_scenarios
        for name in [x if isinstance(x, str) else getattr(x, 'scenario_id', None) or getattr(x, 'id', None) or x['id'] for x in list_scenarios()][:2]:
            try:
                t = time.monotonic()
                art = run_demo_subprocess(name)
                print(f"in the gateway itself: {name} {time.monotonic() - t:.1f} s", [(e.get('method'), e.get('error')) for e in art['estimates']], flush=True)
            except Exception as exc:
                print("in the gateway itself:", name, type(exc).__name__, exc, flush=True)
        peak.update(all=0.0, child=0.0)
    ctx = multiprocessing.get_context("spawn" if how == "spawn" else "fork")
    pool = ProcessPoolExecutor(max_workers=1, mp_context=ctx)
    from counterfactual_service.demo_scenarios import list_scenarios
    names = [x if isinstance(x, str) else getattr(x, 'scenario_id', None) or getattr(x, 'id', None) or x['id'] for x in list_scenarios()]
    print("scenarios:", names, flush=True)
    for name in [names[0], *names]:
        t = time.monotonic()
        try:
            art = pool.submit(run_demo_subprocess, name).result(timeout=240)
            print(f"{how}: {name} {time.monotonic() - t:.1f} s; methods", [(e.get('method'), (e.get('error') or '')[:60]) for e in art['estimates']],
                  f"peak so far: both {peak['all']:.0f} MB, the audit process {peak['child']:.0f} MB", flush=True)
        except TimeoutError:
            print(f"{how}: {name} HANGS (no answer after 240 s)", flush=True)
            for c in children(os.getpid()):
                os.system(f"sudo -n {sys.prefix}/bin/py-spy dump --native --pid {c}")
            break
    os._exit(0)


if __name__ == "__main__":
    main()
