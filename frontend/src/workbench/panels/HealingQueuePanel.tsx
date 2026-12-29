/* Healing Queue — native panel. shadcn/ui + Tailwind (frontend/CLAUDE.md):
   ui-kit primitives + token utilities, no inline styles. Repairs that wait for a
   person, via healingService, with approve / reject; below them the proposals a person
   has decided on, where an approval ends and a refusal can be taken back (BUG-728). */
import { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';

import { Panel, PanelHeader } from '@/components/ui-kit/panel';
import { Button } from '@/components/ui-kit/button';
import { EmptyState } from '@/components/ui-kit/empty-state';
import { cn } from '@/lib/cn';
import { asWaiting, healingService, type PendingRecovery, type RepairProposal } from '../../services/api';
import { EndApproval } from '../EndApproval';
import { checkResult, decisionQuestion, localDay, sourceName } from '../healing';
import { RepairDetails } from '../RepairDetails';

/* What a person decided, as long as it stands. An approval that ended by itself is asked for again by the next load. */
const decisionMade = ({ status, decided_by, decided_at, expires_at }: RepairProposal) => {
  if (status === 'approved') return `Approved by ${decided_by} until ${localDay(expires_at ?? '')}`;
  return `${status === 'rejected' ? 'Rejected' : 'Approval ended'} by ${decided_by} on ${localDay(decided_at ?? '')}: loads that need it are held`;
};

export default function HealingQueuePanel() {
  const [pending, setPending] = useState<PendingRecovery[] | null>(null);
  const [decided, setDecided] = useState<RepairProposal[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // BUG-253: an approved repair changes every later batch, so it takes a second, explicit click.
  const [armed, setArmed] = useState<{ id: string; kind: 'approve' | 'reject' } | null>(null);

  const load = useCallback(async () => {
    try {
      const [waiting, proposals] = await Promise.all([healingService.pending(), healingService.proposals('all')]);
      setPending(waiting);
      setDecided(proposals.filter((p) => ['approved', 'rejected', 'revoked'].includes(p.status)));
      setError(null);
    } catch {
      setError('Could not load the healing queue.');
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const act = useCallback(async (repair: PendingRecovery, kind: 'approve' | 'reject') => {
    setBusy(repair.id);
    setArmed(null);
    try {
      const approver = 'workbench-operator';
      if (kind === 'approve') await healingService.approve(repair, approver, 'approved via workbench');
      else await healingService.reject(repair, approver, 'rejected via workbench');
      await load();
    } catch {
      setError(`Could not ${kind} the repair. Refresh and try again.`);
    } finally {
      setBusy(null);
    }
  }, [load]);

  const count = pending?.length ?? 0;

  const confirmation = (r: PendingRecovery, kind: 'approve' | 'reject') => (
    <div className="flex flex-wrap items-center gap-2" role="group" aria-label={`Confirm ${kind === 'approve' ? 'approval' : 'rejection'} of ${sourceName(r)}`}>
      <span className="text-xs text-text-secondary">{decisionQuestion(kind === 'approve', r)}</span>
      <Button size="xs" variant={kind === 'approve' ? 'default' : 'destructive'} onClick={() => act(r, kind)} disabled={busy === r.id}>
        {kind === 'approve' ? 'Confirm approve' : r.changes_data ? 'Confirm reject' : 'Confirm dismiss'}
      </Button>
      <Button variant="ghost" size="xs" onClick={() => setArmed(null)}>Cancel</Button>
    </div>
  );

  return (
    <div className="flex flex-col gap-3.5" data-testid="wb-healing-panel">
      <div className="flex items-center gap-3">
        <span className="font-mono text-2xs text-text-tertiary">
          {pending === null && !error ? 'loading…' : `${count} waiting for a decision`}
        </span>
        <div className="flex-1" />
        <Button variant="outline" size="sm" onClick={load}>
          <RefreshCw /> Refresh
        </Button>
      </div>

      {error && <div className="border border-border bg-secondary px-3 py-1.5 font-mono text-xs text-danger">{error}</div>}

      <Panel>
        {pending === null && !error && <div className="px-4 py-3.5 text-xs text-text-tertiary">Loading healing queue…</div>}
        {error && pending === null && (
          <EmptyState intent="error" title="Unavailable" action={<Button variant="outline" size="sm" onClick={load}>Retry</Button>} />
        )}
        {pending !== null && count === 0 && !error && (
          <EmptyState intent="awaiting" title="Nothing to decide" description="A repair AURA can't prove from the data waits here for a person." />
        )}
        {(pending ?? []).map((r, i) => (
          <div key={r.id} className={cn('flex flex-col gap-2 px-4 py-2.5', i > 0 && 'border-t border-border')}>
            <div className="flex items-center gap-2.5">
              <span className="size-1.5 shrink-0 bg-warn" />
              <span className="text-sm font-semibold text-card-foreground wrap-anywhere">{sourceName(r)}</span>
            </div>
            {r.diagnosis && <div className="text-xs leading-snug text-text-secondary">{r.diagnosis}</div>}
            <div className="text-xs text-text-primary"><RepairDetails {...r} /></div>
            {r.changes_data && (
              <div className="font-mono text-2xs text-text-tertiary">
                {checkResult(r)}
                {typeof r.post_kl_divergence === 'number' && ` · shift score after the repair ${r.post_kl_divergence.toFixed(2)}`}
              </div>
            )}
            {armed?.id === r.id ? confirmation(r, armed.kind) : (
              <div className="flex gap-2">
                {r.changes_data && <Button size="xs" onClick={() => setArmed({ id: r.id, kind: 'approve' })} disabled={busy === r.id}>Approve</Button>}
                <Button variant="outline" size="xs" className={cn(r.changes_data && 'text-danger')} onClick={() => setArmed({ id: r.id, kind: 'reject' })} disabled={busy === r.id}>
                  {r.changes_data ? 'Reject' : 'Dismiss'}
                </Button>
              </div>
            )}
          </div>
        ))}
      </Panel>
      {count > 0 && <p className="text-2xs text-text-tertiary">Each decision is saved with your name and the time.</p>}

      {decided.length > 0 && (
        <Panel data-testid="wb-healing-decided">
          <PanelHeader title="Decided" />
          {decided.map((p, i) => (
            <div key={p.id} className={cn('flex flex-col gap-2 px-4 py-2.5', i > 0 && 'border-t border-border')}>
              <span className="text-sm font-semibold text-card-foreground wrap-anywhere">{sourceName(asWaiting(p))}</span>
              <div className="text-xs text-text-primary wrap-anywhere">{p.effect}</div>
              <div className="flex flex-wrap items-center gap-2 text-xs text-text-secondary">
                <span className="wrap-anywhere">{decisionMade(p)}</span>
                {p.status === 'approved' && <EndApproval proposalId={p.id} column={p.repair.column} onEnded={load} />}
                {p.status !== 'approved' && armed?.id !== p.id && (
                  <Button size="xs" variant="outline" onClick={() => setArmed({ id: p.id, kind: 'approve' })} disabled={busy === p.id}>Approve</Button>
                )}
              </div>
              {armed?.id === p.id && confirmation(asWaiting(p), 'approve')}
            </div>
          ))}
        </Panel>
      )}
    </div>
  );
}
