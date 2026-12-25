/* Takes back a person's approval of a repair. The next load that needs the repair is held,
   so like every other decision it takes a second, explicit click (BUG-253). */
import { useState } from 'react';

import { Button } from '@/components/ui-kit/button';
import { healingService } from '../services/api';

type Props = { proposalId: string; column: string; onEnded: () => void };

export function EndApproval({ proposalId, column, onEnded }: Props) {
  const [phase, setPhase] = useState<'idle' | 'armed' | 'ending'>('idle');
  const [failure, setFailure] = useState<string | null>(null);

  const end = async () => {
    setPhase('ending');
    try {
      await healingService.endApproval(proposalId);
      onEnded();
    } catch (e) {
      setFailure((e as { status?: number } | null)?.status === 409
        ? 'This approval has already ended.' : 'Could not end the approval. Try again.');
    } finally {
      setPhase('idle');
    }
  };

  if (phase === 'idle') {
    return (
      <span className="inline-flex flex-wrap items-center gap-2">
        <Button
          type="button" variant="outline" size="xs" className="text-card-foreground"
          data-testid={`end-approval-${proposalId}`} aria-label={`End the approval of the repair for column ${column}`}
          onClick={() => { setFailure(null); setPhase('armed'); }}
        >
          End approval
        </Button>
        {failure && <span role="alert" className="text-danger">{failure}</span>}
      </span>
    );
  }
  return (
    <span role="group" aria-label={`Confirm the end of the approval for column ${column}`} className="inline-flex flex-wrap items-center gap-2">
      <span>The next load that needs this repair is then held. You can approve it again later.</span>
      <Button type="button" size="xs" variant="destructive" autoFocus data-testid={`confirm-end-approval-${proposalId}`} onClick={end} disabled={phase === 'ending'}>
        {phase === 'ending' ? 'Ending…' : 'Confirm end'}
      </Button>
      <Button type="button" size="xs" variant="ghost" className="text-card-foreground" onClick={() => setPhase('idle')} disabled={phase === 'ending'}>
        Cancel
      </Button>
    </span>
  );
}
