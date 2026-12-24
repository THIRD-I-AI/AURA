"""S31b — /demo endpoint tests."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from counterfactual_service import main as m
from counterfactual_service.main import app
from shared.auth import create_access_token


def _auth(sub: str = "demo-tester", org: str = "org-demo") -> dict:
    return {"Authorization": f"Bearer {create_access_token({'sub': sub, 'org_id': org})}"}


# Job endpoints are tenant-scoped now (see main._new_job), so the demo producer
# and the job poller must present the SAME token or the poll reads as a 404.
#
# BUG-014: `client` used to be constructed with `headers=_auth()` bound once
# at module-collection time, minting the JWT at minute 0 of the whole pytest
# run. `access_token_expire_minutes` defaults to 30 (shared/config.py); a
# slow full-suite run (observed: 1h25m under load, vs ~15m unloaded) lets
# the token expire before this module's tests execute, turning every
# request here into a 401 -- the same class of bug already fixed in
# test_counterfactual_sprint9.py's `_auth()`. Fresh headers per call instead.
client = TestClient(app)
DEMO_METHODS = {"double_ml", "tmle", "iv"}


# ── Tier A: endpoint wiring (no real audit) ─────────────────────────

def test_a_token_bound_at_collection_time_would_have_expired_by_request_time():
    """BUG-014 regression: reproduces the exact failure mode directly.

    A token minted with the same expiry the OLD module-level
    `client = TestClient(app, headers=_auth())` would have used, but
    already past its `exp` claim -- simulating "the pytest run took
    longer than access_token_expire_minutes before this module's tests
    executed". That stale header alone must 401 (auth is genuinely
    enforced, not a broken test). The actual `client` fixture below mints
    a fresh header per call instead of reusing one bound at import time,
    so it is never subject to this failure mode regardless of how long
    the surrounding suite takes.
    """
    stale_token = create_access_token(
        {"sub": "demo-tester", "org_id": "org-demo"}, expires_delta=timedelta(minutes=-1),
    )
    r = client.get(
        "/counterfactual/jobs/ca_whatever",
        headers={"Authorization": f"Bearer {stale_token}"},
    )
    assert r.status_code == 401, "expired token should be rejected -- sanity check"

    r2 = client.get("/counterfactual/jobs/ca_whatever", headers=_auth())
    assert r2.status_code == 404, (
        "a freshly-minted token per call must authenticate fine regardless of collection-time "
        "timing -- 404 (job not found) proves auth passed, unlike the stale-token 401 above"
    )

    # Structural guard: `client` itself must carry no bound Authorization
    # header -- that's what makes every call site's explicit `headers=_auth()`
    # load-bearing instead of decorative. If this ever regresses back to
    # `TestClient(app, headers=_auth())`, this assertion catches it even
    # though every individual test would still pass in a fast local run.
    assert "authorization" not in {k.lower() for k in client.headers.keys()}, (
        "client must not have a bound Authorization header -- BUG-014 was exactly "
        "this, a token minted once at module-collection time"
    )


def test_list_demo_scenarios():
    r = client.get("/counterfactual/demo/scenarios", headers=_auth())
    assert r.status_code == 200
    ids = [s["id"] for s in r.json()["scenarios"]]
    assert "fair_lending" in ids


def test_unknown_scenario_404():
    r = client.post("/counterfactual/demo/does_not_exist", headers=_auth())
    assert r.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_id", [s["id"] for s in m.list_scenarios()])
async def test_an_example_nobody_prepared_runs_and_is_kept_for_the_next_visitor(monkeypatch, scenario_id):
    """BUG-645: the front page's five "Run" buttons were answered 503 on every deployment,
    because no deploy step runs warm_demos. The first visitor's run is live; the result, which
    belongs to no tenant, is the next visitor's at once."""
    import httpx

    runs = []

    async def engine(query, df, methods, critic_timeout, tenant=None):
        runs.append((len(df), methods, critic_timeout, tenant))
        return SimpleNamespace(rendered={}, model_dump=lambda mode: {"audit_record_hash": "ab" * 32})

    monkeypatch.setattr(m, "_demo_last_good", {})
    monkeypatch.setattr(m, "get_audit_pool", lambda: None)  # the default thread executor: no child to spawn
    monkeypatch.setattr("counterfactual_service.engine.run_job", engine)
    monkeypatch.setattr("counterfactual_service.renderers.render", lambda artifact, audience: {})
    url = f"/counterfactual/demo/{scenario_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as visitor:
        first = await visitor.post(url, headers=_auth())
        assert first.status_code == 200 and first.json()["cached"] is False
        job_id = first.json()["job_id"]
        await m._jobs[job_id]["_task"]
        done = (await visitor.get(f"/counterfactual/jobs/{job_id}", headers=_auth())).json()
        second = await visitor.post(url, headers=_auth(sub="someone-else", org="org-other"))
    assert done["state"] == "succeeded" and done["artifact"]["audit_record_hash"] == "ab" * 32
    assert second.json()["cached"] is True
    assert len(runs) == 1 and runs[0][0] > 100 and runs[0][1:] == (m._DEMO_METHODS, 8.0, None)


def test_an_example_is_refused_while_the_engine_is_full(monkeypatch):
    """The live run an unprepared example starts is under the same limit as any other audit."""
    monkeypatch.setattr(m, "_demo_last_good", {})
    monkeypatch.setattr(m, "_jobs", {f"ca_{i}": {"state": "running"} for i in range(m.MAX_LIVE_AUDIT_JOBS)})
    r = client.post("/counterfactual/demo/fair_lending", headers=_auth())
    assert r.status_code == 429 and r.headers["retry-after"] == "30"


def test_demo_reachable_through_gateway():
    """The gateway proxies /api/v1/counterfactual/demo/* — the paths S31a's
    frontend builds against."""
    from api_gateway.main import app as gateway_app
    gc = TestClient(gateway_app)
    r = gc.get("/api/v1/counterfactual/demo/scenarios")
    assert r.status_code == 200
    assert any(s["id"] == "fair_lending" for s in r.json()["scenarios"])


def test_demo_serves_prewarmed_artifact_instantly(monkeypatch):
    """When a scenario is pre-warmed, POST returns the sealed artifact as an
    already-complete job — no waiting on the live fan-out."""
    fake = {
        "audit_record_hash": "deadbeefcafe",
        "estimates": [{"method": "iv", "point": -0.23, "error": None}],
        "signature_status": "signed",
        "signing_key_source": "persisted_file",
    }
    monkeypatch.setitem(m._demo_last_good, "fair_lending", fake)
    r = client.post("/counterfactual/demo/fair_lending", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["cached"] is True and body["scenario_id"] == "fair_lending"
    jr = client.get(f"/counterfactual/jobs/{body['job_id']}", headers=_auth()).json()
    assert jr["state"] == "succeeded"
    assert jr["artifact"]["audit_record_hash"] == "deadbeefcafe"


def test_job_poll_requires_a_token():
    r = TestClient(app).get("/counterfactual/jobs/ca_whatever")
    assert r.status_code == 401


def test_another_tenant_cannot_read_this_tenants_job(monkeypatch):
    """Cross-tenant isolation on the job poller. Holding a valid job id is not
    authorization — an audit result belongs to the org that produced it. The
    response must be a 404, identical to a job that never existed, so it can't
    be used to confirm which ids are real."""
    monkeypatch.setitem(m._demo_last_good, "fair_lending", {"audit_record_hash": "secret"})
    job_id = client.post("/counterfactual/demo/fair_lending", headers=_auth()).json()["job_id"]

    intruder = TestClient(app, headers=_auth(sub="mallory", org="org-other"))
    r = intruder.get(f"/counterfactual/jobs/{job_id}")
    assert r.status_code == 404
    assert "secret" not in r.text

    # ...and the owning tenant still reads it fine.
    assert client.get(f"/counterfactual/jobs/{job_id}", headers=_auth()).json()["state"] == "succeeded"


# ── Tier B: the real audit (needs econml + dowhy) ───────────────────

def test_audit_estimators_agree_and_iv_valid():
    pytest.importorskip("econml")
    import asyncio

    from counterfactual_service.demo_scenarios import get_scenario
    from counterfactual_service.engine import run_estimators
    sc = get_scenario("fair_lending")
    q = sc.query()
    est = asyncio.run(run_estimators(
        sc.build_dataset(), q.treatment, q.outcome, q.dag.model_dump(),
        methods=list(DEMO_METHODS), request_hash="t",
    ))
    by = {e.method: e for e in est}
    assert DEMO_METHODS.issubset(by)
    # The flag lowers approval — every estimator agrees on direction.
    for meth in DEMO_METHODS:
        assert by[meth].error is None, by[meth].error
        assert by[meth].point < 0, f"{meth} expected negative effect, got {by[meth].point}"
    # IV is the rigorous (officer-leniency) estimate; CI brackets the point.
    iv = by["iv"]
    assert iv.ci_lower < iv.point < iv.ci_upper


def test_pdf_renders_with_verdict_and_attestation():
    pytest.importorskip("reportlab")
    from counterfactual_service import pdf_renderer
    art = {
        "record_id": "ca_demo", "confidence": "high",
        "audit_record_hash": "abc123def4567890", "dataset_fingerprint": "fp",
        "schema_version": "v1",
        "signature_status": "signed", "signing_key_source": "persisted_file",
        "query": {
            "question": "did the high-risk flag lower approval?",
            "treatment": {"column": "flagged_high_risk", "actual": 1.0, "counterfactual": 0.0},
            "outcome": {"column": "approved", "agg": "mean", "window": ["1970-01-01", "2100-01-01"]},
        },
        "estimates": [
            {"method": "double_ml", "point": -0.39, "ci_lower": -0.45, "ci_upper": -0.33, "n_samples": 800, "error": None},
            {"method": "tmle", "point": -0.40, "ci_lower": -0.46, "ci_upper": -0.34, "n_samples": 800, "error": None},
            {"method": "iv", "point": -0.23, "ci_lower": -0.35, "ci_upper": -0.11, "n_samples": 800, "error": None},
        ],
        "refutations": [], "challenges": [],
    }
    pdf = pdf_renderer.render_pdf(art)
    assert pdf is not None and pdf[:4] == b"%PDF"
    assert len(pdf) > 1500


def test_pdf_renders_from_persisted_string_numbers():
    """The persistence layer serialises numeric fields as STRINGS (canonical
    JSON for byte-stable replay). report.pdf reads the persisted artifact, so
    the renderer must coerce — regression for the report.pdf 500 the live demo
    exposed."""
    pytest.importorskip("reportlab")
    from counterfactual_service import pdf_renderer
    art = {
        "record_id": "ca_demo", "confidence": "medium",
        "audit_record_hash": "abc123def4567890",
        "dataset_fingerprint": "fp", "schema_version": "v1",
        "signature_status": "signed", "signing_key_source": "persisted_file",
        "query": {
            "question": "q?",
            "treatment": {"column": "flagged_high_risk", "actual": 1.0, "counterfactual": 0.0},
            "outcome": {"column": "approved", "agg": "mean", "window": ["1970-01-01", "2100-01-01"]},
        },
        # Numbers as strings, exactly as persistence.read_artifact returns them.
        "estimates": [
            {"method": "double_ml", "point": "-0.393147", "ci_lower": "-0.45", "ci_upper": "-0.33", "n_samples": 800, "error": None},
            {"method": "iv", "point": "-0.232242", "ci_lower": "-0.35", "ci_upper": "-0.11", "n_samples": 800, "error": None},
        ],
        "refutations": [
            {"refuter": "placebo", "estimate_after": "0.000000", "p_value": "0.000000", "passed": True, "error": None},
            {"refuter": "sensitivity", "estimate_after": "-0.183501", "p_value": None, "passed": True, "error": None},
        ],
        "challenges": [],
    }
    pdf = pdf_renderer.render_pdf(art)
    assert pdf is not None and pdf[:4] == b"%PDF"
    assert len(pdf) > 1500


def test_full_audit_is_hashed_and_signed(tmp_path, monkeypatch):
    pytest.importorskip("econml")
    pytest.importorskip("dowhy")
    import asyncio

    # BUG-303: this test had only ever run on a developer machine. With no directory
    # configured the engine writes its audit log and critic cache under /var/log/aura,
    # which a CI runner cannot create.
    monkeypatch.setenv("AURA_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("AURA_CRITIC_CACHE_DIR", str(tmp_path / "critic-cache"))

    from counterfactual_service.demo_scenarios import get_scenario
    from counterfactual_service.engine import run_job
    sc = get_scenario("fair_lending")
    art = asyncio.run(run_job(sc.query(), df=sc.build_dataset(), methods=m._DEMO_METHODS))
    methods = {e.method for e in art.estimates}
    assert DEMO_METHODS.issubset(methods)
    assert art.audit_record_hash
    assert art.signature_status == "signed"
    assert art.signing_key_source in ("persisted_file", "env_hex", "env_pem", "ephemeral")
