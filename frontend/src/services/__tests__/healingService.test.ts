import { afterEach, describe, expect, it, vi } from 'vitest';

import { asWaiting, healingService, type RepairProposal } from '../api';

const PROPOSAL: RepairProposal = {
  id: 'prop-1', source_id: 'orders', status: 'pending', repair: { type: 'rescale', column: 'amount' },
  summary: 'the unit changed', effect: "Divides 'amount' by 100.", rows_held: 600, first_seen_at: '2026-12-24T12:00:00',
  decided_by: null, decided_at: null, expires_at: null,
};
const GUESS = { id: 'rec-1', source_id: 'refunds', status: 'pending_approval', changes_data: true };

function answering(answers: Record<string, unknown>) {
  const sent: Array<{ path: string; body: unknown }> = [];
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = String(url).replace(/^.*\/uasr/, '/uasr');
    sent.push({ path, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const found = Object.entries(answers).find(([start]) => path.startsWith(start));
    return Promise.resolve(new Response(JSON.stringify(found?.[1] ?? {}), {
      status: found ? 200 : 500, headers: { 'Content-Type': 'application/json' },
    }));
  }));
  return sent;
}

// BUG-727: the queue read only the recoveries, so a held load showed a guess and never the proposal.
describe('healingService', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('lists the proposals that wait for a person before the guesses', async () => {
    answering({ '/uasr/proposals?status=pending': { proposals: [PROPOSAL] }, '/uasr/recovery/pending': { pending: [GUESS] } });
    const waiting = await healingService.pending();
    expect(waiting.map((r) => r.id)).toEqual(['prop-1', 'rec-1']);
    expect(waiting[0]).toMatchObject({
      source_id: 'orders', diagnosis: 'the unit changed', effect: "Divides 'amount' by 100.", changes_data: true, shim_code: null,
      created_at: '2026-12-24T12:00:00', proposal: PROPOSAL });
    expect(waiting[1].proposal).toBeUndefined();
  });

  it('fails when either list cannot be read, instead of showing half a queue', async () => {
    answering({ '/uasr/recovery/pending': { pending: [GUESS] } });
    await expect(healingService.pending()).rejects.toMatchObject({ status: 500 });
  });

  it('decides on a proposal and on a guess where each is kept', async () => {
    const sent = answering({ '/uasr/': { status: 'ok' } });
    await healingService.approve(asWaiting(PROPOSAL), 'ui', 'sure');
    await healingService.reject(asWaiting(PROPOSAL), 'ui', 'no');
    await healingService.approve({ id: 'rec-1' }, 'ui');
    await healingService.reject({ id: 'rec-1' }, 'ui', 'no');
    await healingService.endApproval('prop-1');
    expect(sent).toEqual([
      { path: '/uasr/proposals/prop-1/approve', body: { approver: 'ui', note: 'sure', expires_in_days: 90 } },
      { path: '/uasr/proposals/prop-1/reject', body: { approver: 'ui', reason: 'no' } },
      { path: '/uasr/recovery/rec-1/approve', body: { approver: 'ui', note: null } },
      { path: '/uasr/recovery/rec-1/reject', body: { approver: 'ui', reason: 'no' } },
      { path: '/uasr/proposals/prop-1/revoke', body: { approver: 'ui', reason: 'ended on the screen' } },
    ]);
  });
});
