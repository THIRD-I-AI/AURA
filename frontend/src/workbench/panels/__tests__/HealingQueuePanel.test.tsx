import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../services/api', () => ({
  healingService: { pending: vi.fn(), approve: vi.fn(), reject: vi.fn() },
}));

import { healingService } from '../../../services/api';
import HealingQueuePanel from '../HealingQueuePanel';

const recovery = {
  id: 'rec-1', drift_event_id: 'd1', source_id: 'orders', status: 'pending',
  diagnosis: 'schema drift', generation_method: 'template', validation_passed: true, post_kl_divergence: 0.01,
  effect: "Divides 'amount' by 2. The factor is a guess.", changes_data: true,
  shim_code: 'def transform(rows): ...', decided_by: null, decision_note: null, decided_at: null, created_at: '2026-01-01T00:00:00',
};

// BUG-644: the queue asked for an approval without saying what it does to the data,
// and offered to approve "repairs" that change nothing.
describe('HealingQueuePanel says what a person decides on (BUG-644)', () => {
  beforeEach(() => vi.clearAllMocks());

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
    await waitFor(() => expect(healingService.reject).toHaveBeenCalledWith('rec-1', 'workbench-operator', 'rejected via workbench'));
  });
});

// BUG-253: Approve/Reject decided on one click, without the confirm step the
// Cockpit's version of the same queue has.
describe('HealingQueuePanel decisions need a confirming click (BUG-253)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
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
    await waitFor(() => expect(healingService.approve).toHaveBeenCalledWith('rec-1', 'workbench-operator', 'approved via workbench'));
  });

  it('reject can be cancelled without calling the service', async () => {
    const user = userEvent.setup();
    render(<HealingQueuePanel />);
    await user.click(await screen.findByRole('button', { name: 'Reject' }));
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(healingService.reject).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Reject' }));
    await user.click(screen.getByRole('button', { name: 'Confirm reject' }));
    await waitFor(() => expect(healingService.reject).toHaveBeenCalledWith('rec-1', 'workbench-operator', 'rejected via workbench'));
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
