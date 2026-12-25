import { afterEach, describe, expect, it, vi } from 'vitest';

import { pipelineService } from '../api';

/** Stubs fetch with one JSON answer and returns the stub, so a test can read the request. */
function respond(status: number, body: unknown) {
  const stub = vi.fn((_url: string, _init?: RequestInit) => Promise.resolve(new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })));
  vi.stubGlobal('fetch', stub);
  return stub;
}

// ADR-002 phase 2c: the Pipelines notice approves a held repair through the gateway; the
// component tests mock this method, so the request itself is pinned here.
describe('pipelineService.approveRepairProposal', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('posts the approval for that proposal and returns the gateway answer', async () => {
    const stub = respond(200, { status: 'approved', proposal: { id: 'ab12cd34' } });

    const out = await pipelineService.approveRepairProposal('ab12cd34', 90);

    const [url, init] = stub.mock.calls[0];
    expect(url).toMatch(/\/uasr\/proposals\/ab12cd34\/approve$/);
    expect(init?.method).toBe('POST');
    // The server records the signed-in user as the decider; 'ui' is only its fallback.
    expect(JSON.parse(String(init?.body))).toEqual({ approver: 'ui', note: null, expires_in_days: 90 });
    expect(out).toEqual({ status: 'approved', proposal: { id: 'ab12cd34' } });
  });

  it('sends a note when given one', async () => {
    const stub = respond(200, { status: 'approved', proposal: {} });

    await pipelineService.approveRepairProposal('ab12cd34', 30, 'matches the invoices');

    expect(JSON.parse(String(stub.mock.calls[0][1]?.body))).toEqual({
      approver: 'ui', note: 'matches the invoices', expires_in_days: 30,
    });
  });

  it('cannot be pointed at another route by a crafted id', async () => {
    const stub = respond(404, { detail: 'Proposal not found' });

    await pipelineService.approveRepairProposal('../recovery/x', 90).catch(() => undefined);

    expect(stub.mock.calls[0][0]).toMatch(/\/uasr\/proposals\/\.\.%2Frecovery%2Fx\/approve$/);
  });

  it.each([404, 409, 503])('rejects with HTTP %i so callers can tell the cases apart', async (status) => {
    respond(status, { detail: 'refused' });

    await expect(pipelineService.approveRepairProposal('ab12cd34', 90)).rejects.toMatchObject({
      status, message: 'refused',
    });
  });
});
