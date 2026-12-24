import { useEffect, useState } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import { auditApi } from './auditApi';
import { AuthNav } from '../auth/AuthNav';
import { EmptyState } from '@/components/ui-kit/empty-state';
import { Button } from '@/components/ui-kit/button';
import type { Scenario } from './types';

export function AuditFrontDoor({ embedded = false }: { embedded?: boolean } = {}) {
  const navigate = useNavigate();
  const [scenarios, setScenarios] = useState<Scenario[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [launching, setLaunching] = useState<string | null>(null);
  // BUG-255: a failed run used to set `error`, which renders as "Couldn't load
  // scenarios" and hides the list -- the wrong cause, and no way to try again.
  const [runError, setRunError] = useState<string | null>(null);

  const load = () => {
    setError(null);
    auditApi.listScenarios().then(setScenarios).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };
  useEffect(load, []);

  const run = async (id: string) => {
    setLaunching(id);
    setRunError(null);
    try {
      const { job_id } = await auditApi.runScenario(id);
      navigate(`/audit/${job_id}`);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setRunError(/^HTTP 401/.test(message)
        ? 'Sign in to run an audit.'
        : /^HTTP 429/.test(message)
          ? 'Too many audits are running. Try again in a moment.'
          : 'The audit could not be started. Try again.');
      setLaunching(null);
    }
  };

  return (
    <div data-testid="audit-front-door">
      <div className="flex flex-wrap items-start justify-between gap-x-8 gap-y-3">
        <h1 className="m-0 max-w-[24ch] font-display text-[clamp(1.9rem,4.2vw,3.25rem)] leading-[1.05] font-bold tracking-[-0.035em] text-balance">
          Cryptographically-verifiable compliance audits
        </h1>
        {!embedded && <AuthNav />}
      </div>
      <p className="text-text-secondary text-lg leading-relaxed mt-4 mb-6 max-w-[56ch]">
        Pick a regulated-decision scenario. Watch the audit run. Get a signed
        certificate anyone can verify.
      </p>
      <div data-testid="aud-trust-band" className="inline-flex items-center gap-2 font-mono text-xs text-text-secondary bg-raised border border-border rounded-none py-2 px-3 mb-8">
        <span aria-hidden="true">⬢</span>
        Every result is ED25519-signed and independently verifiable.
      </div>

      {error && (
        <EmptyState
          data-testid="scenarios-error"
          intent="error"
          title="Couldn't load scenarios"
          description="The audit gateway didn't respond. Your connection or the service may be down."
          action={
            <Button variant="outline" size="sm" onClick={load}>
              Retry
            </Button>
          }
          className="my-6 min-h-[160px] border border-border bg-secondary"
        />
      )}

      {!scenarios && !error && (
        <EmptyState
          data-testid="scenarios-loading"
          intent="awaiting"
          title="Loading scenarios"
          description="Fetching the available regulated-decision scenarios…"
          className="my-6 min-h-[160px]"
        />
      )}

      {runError && (
        <div role="alert" data-testid="scenario-run-error" className="mb-4 border border-danger/40 bg-danger/10 px-4 py-2.5 font-mono text-xs text-danger">
          {runError}
        </div>
      )}

      <div className="grid grid-cols-[repeat(auto-fill,minmax(264px,1fr))] gap-5">
        {scenarios?.map((s) => (
          <button
            key={s.id}
            data-testid={`scenario-card-${s.id}`}
            className="text-left cursor-pointer bg-surface border border-border rounded-none p-5 transition-[border-color,transform] duration-150 ease-out enabled:hover:border-primary/40 enabled:hover:-translate-y-0.5 disabled:opacity-[0.55] disabled:cursor-progress"
            onClick={() => run(s.id)}
            disabled={launching !== null}
          >
            <span className="font-mono text-2xs uppercase tracking-widest text-primary">{s.vertical}</span>
            <h3 className="my-2 text-md">{s.title}</h3>
            <p className="text-sm text-text-secondary mb-3">{s.description}</p>
            <span className="text-sm text-primary font-semibold">{launching === s.id ? 'Starting…' : 'Run audit →'}</span>
          </button>
        ))}
      </div>

      <p className="mt-8 text-sm flex gap-3 items-center">
        <Link to="/audit/new" className="!text-primary no-underline">Run a custom audit</Link>
        <span aria-hidden="true">·</span>
        {/* Hard nav: intentionally exits the public shell to load the dashboard. */}
        <a href="/app" className="!text-text-tertiary no-underline">Open dashboard</a>
      </p>

      {/* Capability band: always renders, so the page states its value even
          when the scenario list is empty or the gateway is unreachable. */}
      <div className="grid grid-cols-[repeat(auto-fit,minmax(min(240px,100%),1fr))] gap-5 mt-8 pt-6 border-t border-border-subtle" aria-label="Platform capabilities">
        {[
          { k: 'Signed & replayable', t: 'Every conclusion is ED25519-signed and deterministically replayable — auditors re-run the exact decision, not a screenshot of it.' },
          { k: 'Self-healing data', t: 'Pipelines detect drift and repair themselves (MAPE-K) across NetSuite, Workday, and Kafka — every human override signed to a WORM log.' },
          { k: 'Fail-closed by design', t: 'PII perimeter masking, tamper-evident audit ledger, and fail-closed auth. Nothing crosses the boundary unsigned or unmasked.' },
        ].map((c) => (
          <div key={c.k} className="border-t-2 border-primary/40 pt-3">
            <span className="block font-mono text-2xs uppercase tracking-widest text-primary font-semibold">{c.k}</span>
            <p className="text-sm text-text-secondary leading-[1.6] mt-2">{c.t}</p>
          </div>
        ))}
      </div>
    </div>
  );
}
