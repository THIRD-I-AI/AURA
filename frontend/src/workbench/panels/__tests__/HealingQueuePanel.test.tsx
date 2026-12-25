import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../services/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../../services/api')>(),
  healingService: { pending: vi.fn(), proposals: vi.fn(), approve: vi.fn(), reject: vi.fn(), endApproval: vi.fn() },
}));

import { asWaiting, healingService, type RepairProposal } from '../../../services/api';
import HealingQueuePanel from '../HealingQueuePanel';

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(healingService.proposals).mockResolvedValue([]);
});

const recovery = {
  id: 'rec-1', drift_event_id: 'd1', source_id: 'orders', status: 'pending',
  diagnosis: 'schema drift', generation_method: 'template', validation_passed: true, post_kl_divergence: 0.01,
  effect: "Divides 'amount' by 2. The factor is a guess.", changes_data: true,
  shim_code: 'def transform(rows): ...', decided_by: null, decision_note: null, decided_at: null, created_at: '2026-01-01T00:00:00',
};

// BUG-644: the queue asked for an approval without saying what it does to the data,
// and offered to approve "repairs" that change nothing.
describe('HealingQueuePanel says what a person decides on (BUG-644)', () => {
  it('shows what the repair does, its code and how long it waits, and asks what the approval means', async () => {
    vi.mocked(healingService.pending).mockResolvedValue([recovery]);
    render(<HealingQueuePanel />);
    expect(await screen.findByText("Divides 'amount' by 2. The factor is a guess.")).toBeInTheDocument();
    expect(screen.getByText('def transform(rows): ...').closest('details')).not.toHaveAttribute('open');
    // The server's time is UTC and does not say so.
    const since = new Date(Date.UTC(2026, 0, 1)).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
    expect(screen.getByText(`Waiting since ${since}`)).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.getByText('Run this on every new batch from this source, until one arrives that is right without it?')).toBeInTheDocument();
  });

  it('says so when a repair does not tell what it does', async () => {
    vi.mocked(healingService.pending).mockResolvedValue([{ ...recovery, effect: null }]);
    render(<HealingQueuePanel />);
    expect(await screen.findByText('This repair does not say what it does. Read its code before you decide.')).toBeInTheDocument();
  });

  it('offers only to dismiss what changes nothing', async () => {
    const user = userEvent.setup();
    vi.mocked(healingService.pending).mockResolvedValue([
      { ...recovery, effect: 'Changes nothing: AURA has no repair for this.', changes_data: false, validation_passed: null }]);
    vi.mocked(healingService.reject).mockResolvedValue({ status: 'ok' });
    render(<HealingQueuePanel />);
    await user.click(await screen.findByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByRole('button', { name: /approve/i })).not.toBeInTheDocument();
    expect(screen.queryByText('not tested')).not.toBeInTheDocument();
    expect(screen.getByText('Take this off the list? The next batch with the same problem brings it back.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Confirm dismiss' }));
    await waitFor(() => expect(healingService.reject).toHaveBeenCalledWith(expect.objectContaining({ id: 'rec-1' }), 'workbench-operator', 'rejected via workbench'));
  });
});

// BUG-253: Approve/Reject decided on one click, without the confirm step the
// Cockpit's version of the same queue has.
describe('HealingQueuePanel decisions need a confirming click (BUG-253)', () => {
  beforeEach(() => {
    vi.mocked(healingService.pending).mockResolvedValue([recovery]);
    vi.mocked(healingService.approve).mockResolvedValue({ status: 'ok' });
    vi.mocked(healingService.reject).mockResolvedValue({ status: 'ok' });
  });

  it('approve: the first click arms, the second commits', async () => {
    const user = userEvent.setup();
    render(<HealingQueuePanel />);
    await user.click(await screen.findByRole('button', { name: 'Approve' }));
    expect(healingService.approve).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Confirm approve' }));
    await waitFor(() => expect(healingService.approve).toHaveBeenCalledWith(expect.objectContaining({ id: 'rec-1' }), 'workbench-operator', 'approved via workbench'));
  });

  it('reject can be cancelled without calling the service', async () => {
    const user = userEvent.setup();
    render(<HealingQueuePanel />);
    await user.click(await screen.findByRole('button', { name: 'Reject' }));
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(healingService.reject).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Reject' }));
    await user.click(screen.getByRole('button', { name: 'Confirm reject' }));
    await waitFor(() => expect(healingService.reject).toHaveBeenCalledWith(expect.objectContaining({ id: 'rec-1' }), 'workbench-operator', 'rejected via workbench'));
  });

  // BUG-643: a decision is a database row with a name and a time. Nothing signs it.
  it('claims no signature, with and without a waiting repair', async () => {
    const user = userEvent.setup();
    const { container, unmount } = render(<HealingQueuePanel />);
    await user.click(await screen.findByRole('button', { name: 'Approve' }));
    expect(container).toHaveTextContent('Each decision is saved with your name and the time.');
    expect(container).not.toHaveTextContent(/\bsign|WORM/i);
    unmount();

    vi.mocked(healingService.pending).mockResolvedValue([]);
    const empty = render(<HealingQueuePanel />);
    expect(await screen.findByText('Nothing to decide')).toBeInTheDocument();
    expect(empty.container).not.toHaveTextContent(/\bsign|WORM/i);
  });
});

const DAY = (at: string) => new Date(at).toLocaleString([], { dateStyle: 'medium' });
const EFFECT = "Divides 'amount' by 100 in every load that fits the history afterwards.";
const proposal = (extra: Partial<RepairProposal> = {}): RepairProposal => ({
  id: 'prop-1', source_id: '6f0c::pipeline:p1:orders', status: 'pending', repair: { type: 'rescale', column: 'amount' },
  summary: "column 'amount' changed units by a factor of 100: restoring it is proposed", effect: EFFECT, rows_held: 1200,
  first_seen_at: '2026-12-20T00:00:00', decided_by: null, decided_at: null, expires_at: null, ...extra,
});
const decided = (status: RepairProposal['status']) => proposal({
  status, decided_by: 'sam@acme.test', decided_at: '2026-12-24T12:00:00', expires_at: '2027-03-24T12:00:00' });

describe('HealingQueuePanel and the proposals (BUG-727)', () => {
  it('asks for what a person can answer before a proposal is approved', async () => {
    const user = userEvent.setup();
    vi.mocked(healingService.pending).mockResolvedValue([asWaiting(proposal())]);
    vi.mocked(healingService.approve).mockResolvedValue({ status: 'approved' });
    render(<HealingQueuePanel />);
    expect(await screen.findByText('pipeline:p1:orders')).toBeInTheDocument();
    expect(screen.getByText(EFFECT)).toBeInTheDocument();
    expect(screen.getByText(`${(1200).toLocaleString()} rows held`)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Approve' }));
    expect(screen.getByRole('group', { name: 'Confirm approval of pipeline:p1:orders' })).toHaveTextContent(
      'Approve only if whoever sends this data confirmed that the unit changed and the currency did not. The approval lasts 90 days');
    await user.click(screen.getByRole('button', { name: 'Confirm approve' }));
    expect(healingService.approve).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'prop-1', proposal: proposal() }), 'workbench-operator', 'approved via workbench');
  });
});

describe('HealingQueuePanel lists what was decided (BUG-728)', () => {
  beforeEach(() => vi.mocked(healingService.pending).mockResolvedValue([]));

  it('says who approved a repair and until when, and ends the approval in two clicks', async () => {
    const user = userEvent.setup();
    vi.mocked(healingService.proposals).mockResolvedValueOnce([decided('approved')]).mockResolvedValueOnce([decided('revoked')]);
    vi.mocked(healingService.endApproval).mockResolvedValue({ status: 'revoked' });
    render(<HealingQueuePanel />);
    expect(await screen.findByText(`Approved by sam@acme.test until ${DAY('2027-03-24T12:00:00Z')}`)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'End the approval of the repair for column amount' }));
    expect(healingService.endApproval).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Confirm end' }));
    expect(healingService.endApproval).toHaveBeenCalledExactlyOnceWith('prop-1');
    expect(await screen.findByText(`Approval ended by sam@acme.test on ${DAY('2026-12-24T12:00:00Z')}: loads that need it are held`)).toBeInTheDocument();
  });

  it.each([['rejected', 'Rejected'], ['revoked', 'Approval ended']] as const)('lets a person approve a %s repair after all', async (status, words) => {
    const user = userEvent.setup();
    vi.mocked(healingService.proposals).mockResolvedValue([decided(status)]);
    vi.mocked(healingService.approve).mockResolvedValue({ status: 'approved' });
    render(<HealingQueuePanel />);
    expect(await screen.findByText(new RegExp(`^${words} by sam@acme.test on`))).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^End/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Approve' }));
    expect(healingService.approve).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Confirm approve' }));
    expect(healingService.approve).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'prop-1', proposal: decided(status) }), 'workbench-operator', 'approved via workbench');
  });

  it('leaves out what waits above and what the next load asks for again by itself', async () => {
    vi.mocked(healingService.proposals).mockResolvedValue([proposal(), decided('expired')]);
    render(<HealingQueuePanel />);
    expect(await screen.findByText('Nothing to decide')).toBeInTheDocument();
    expect(screen.queryByTestId('wb-healing-decided')).not.toBeInTheDocument();
  });
});
