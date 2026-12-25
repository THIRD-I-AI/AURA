/* Healing queue — approve/reject on repairs that wait for a person (S41).
   `healing` + `decideHeal` stay owned by Workbench.tsx: pendingCount (derived
   from `healing`) also feeds the nav badge, stat tiles, and the radar model. */
import { useState } from 'react';
import { cn } from '../../lib/cn';
import { decisionQuestion } from '../healing';
import { RepairDetails } from '../RepairDetails';
import type { Heal } from './types';

type Props = {
  /** Whether the queue was read: an empty list says nothing before that. */
  state: 'loading' | 'ok' | 'error';
  healing: Heal[];
  pendingCount: number;
  decideHeal: (heal: Heal, ok: boolean) => void;
};

const ACTION_CLASS = 'cursor-pointer text-2xs font-semibold rounded-none py-1 px-3 outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50';

export function HealingQueueApprovals({ state, healing, pendingCount, decideHeal }: Props) {
  // BUG-143: an approved repair changes every later batch from its source, so the
  // first click only arms the decision; a second, explicit click commits it.
  const [armed, setArmed] = useState<{ id: string; ok: boolean } | null>(null);
  const commit = (heal: Heal, ok: boolean) => { setArmed(null); decideHeal(heal, ok); };
  return (
    <div className="aw-panel" data-testid="wb-healing">
      <div className="aw-panel-head">
        <div className="aw-panel-title">Healing queue</div>
        {pendingCount > 0
          ? <div className="aw-chip text-[var(--warn)] bg-[var(--warn-dim)]" style={{ fontWeight: 600 }}>{pendingCount} waiting</div>
          : state === 'ok' && <div className="aw-chip aw-pill-accent" style={{ fontWeight: 600 }}>nothing waiting</div>}
      </div>
      <div className="pt-1.5 px-4 pb-3.5">
        {healing.length === 0 && (
          <div className="py-3.5 text-xs text-[var(--text3)] leading-[1.6]">
            {state === 'loading' && 'Loading…'}
            {state === 'error' && 'The queue could not be read. AURA tries again in a few seconds.'}
            {state === 'ok' && "Nothing to decide. A repair AURA can't prove from the data waits here for a person."}
          </div>
        )}
        {healing.map((h) => (
          <div key={h.id} className="py-[11px] border-b border-[var(--hair)]">
            <div className="flex items-center gap-2">
              <div className="aw-mono text-xs font-medium wrap-anywhere">{h.title}</div>
              {h.repair.changes_data && <div className={cn('aw-mono text-2xs font-bold rounded-none py-px px-[7px] border', h.safe ? 'text-[var(--accent)] bg-[var(--accent-dim)] border-[var(--accent)]' : 'text-[var(--warn)] bg-[var(--warn-dim)] border-[var(--warn)]')}>{h.check}</div>}
            </div>
            <div className="mt-[5px] text-2xs text-[var(--text3)]">{h.sub}</div>
            {h.state === 'pending' && <div className="mt-[5px] text-2xs text-[var(--text)]"><RepairDetails {...h.repair} /></div>}
            {h.state === 'pending' && armed?.id === h.id && (
              <div className="mt-2 flex flex-wrap items-center gap-[7px]" role="group" aria-label={`Confirm ${armed.ok ? 'approval' : 'rejection'} of ${h.title}`}>
                <span className="text-2xs text-[var(--text2)]">
                  {decisionQuestion(armed.ok, h.repair)}
                </span>
                <button
                  type="button"
                  autoFocus
                  onClick={() => commit(h, armed.ok)}
                  className={cn(ACTION_CLASS, armed.ok
                    ? 'text-[var(--accent)] bg-[var(--accent-dim)] border border-[var(--accent-bd)]'
                    : 'text-[var(--danger)] bg-[var(--danger-dim)] border border-[var(--danger)]')}
                >
                  {armed.ok ? 'Confirm approve' : h.repair.changes_data ? 'Confirm reject' : 'Confirm dismiss'}
                </button>
                <button
                  type="button"
                  onClick={() => setArmed(null)}
                  className={cn(ACTION_CLASS, 'text-[var(--text2)] bg-transparent border border-[var(--hair)]')}
                >
                  Cancel
                </button>
              </div>
            )}
            {h.state === 'pending' && armed?.id !== h.id && (
              <div className="mt-2 flex gap-[7px]">
                {h.repair.changes_data && (
                  <button
                    type="button"
                    onClick={() => setArmed({ id: h.id, ok: true })}
                    className="cursor-pointer text-2xs font-semibold text-[var(--accent)] bg-[var(--accent-dim)] border border-[var(--accent-bd)] rounded-none py-1 px-3 outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50"
                  >
                    Approve
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setArmed({ id: h.id, ok: false })}
                  className={cn(ACTION_CLASS, 'border', h.repair.changes_data ? 'text-[var(--danger)] bg-[var(--danger-dim)] border-[var(--danger)]' : 'text-[var(--text2)] bg-transparent border-[var(--hair)]')}
                >
                  {h.repair.changes_data ? 'Reject' : 'Dismiss'}
                </button>
              </div>
            )}
            {h.resolution && <div className={cn('aw-mono mt-2 text-2xs font-medium', h.state === 'deployed' ? 'text-[var(--accent)]' : 'text-[var(--danger)]')}>{h.resolution}</div>}
          </div>
        ))}
        <div className="pt-2.5 text-2xs text-[var(--text3)]">Each decision is saved with your name and the time.</div>
      </div>
    </div>
  );
}
