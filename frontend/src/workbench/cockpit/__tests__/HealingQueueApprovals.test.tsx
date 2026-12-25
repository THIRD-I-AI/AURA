import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { HealingQueueApprovals } from '../HealingQueueApprovals';
import type { Heal } from '../types';

const PENDING: Heal = {
  id: 'h1',
  title: 'drift-fix-42',
  check: 'passed its test run',
  safe: true,
  sub: 'column type mismatch on ingest',
  repair: {
    id: 'h1', drift_event_id: 'd1', source_id: 'orders', status: 'pending_approval', diagnosis: null,
    effect: "Turns 'qty' into a whole number.", changes_data: true, shim_code: 'def transform(rows): ...',
    generation_method: 'template', validation_passed: true, post_kl_divergence: null,
    decided_by: null, decision_note: null, decided_at: null, created_at: null,
  },
  state: 'pending',
};

// BUG-106: Approve/Reject used to be plain <div onClick> with no role,
// tabIndex, or keyboard handler — unreachable by keyboard/screen-reader
// users for a safety-critical HITL approval gate on autonomous deploys.
describe('HealingQueueApprovals', () => {
  it('renders Approve/Reject as real, keyboard-reachable buttons', () => {
    render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={vi.fn()} />);

    const approve = screen.getByRole('button', { name: 'Approve' });
    const reject = screen.getByRole('button', { name: /reject/i });

    expect(approve.tagName).toBe('BUTTON');
    expect(reject.tagName).toBe('BUTTON');
    // Real <button> elements are focusable/keyboard-activatable by default —
    // no manual tabIndex/role/onKeyDown patchwork needed, unlike a <div>.
    expect(approve).not.toHaveAttribute('tabindex', '-1');
  });

  // BUG-143: an approved repair changes every later batch, so one stray click
  // must not commit it.
  it('Approve only arms the decision; Confirm approve commits it', () => {
    const decideHeal = vi.fn();
    render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(decideHeal).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /confirm approve/i }));
    expect(decideHeal).toHaveBeenCalledExactlyOnceWith(PENDING, true);
  });

  it('Reject only arms the decision; Confirm reject commits it', () => {
    const decideHeal = vi.fn();
    render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: /^reject$/i }));
    expect(decideHeal).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /confirm reject/i }));
    expect(decideHeal).toHaveBeenCalledExactlyOnceWith(PENDING, false);
  });

  it('Cancel backs out without deciding and restores the original buttons', () => {
    const decideHeal = vi.fn();
    render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));

    expect(decideHeal).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
  });

  // BUG-643: a decision is a database row with a name and a time. Nothing signs it.
  it('claims no signature, before or while deciding', () => {
    const { container } = render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={vi.fn()} />);
    expect(container).toHaveTextContent('Each decision is saved with your name and the time.');
    expect(container).not.toHaveTextContent(/\bsign|WORM/i);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(container).toHaveTextContent('Run this on every new batch from this source, until one arrives that is right without it?');
    expect(container).not.toHaveTextContent(/\bsign|WORM/i);
  });

  // BUG-644: the card named the fault, never what approving would do to the data.
  it('says what the repair does, and offers only to dismiss one that changes nothing', () => {
    const decideHeal = vi.fn();
    const { rerender } = render(<HealingQueueApprovals state="ok" healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);
    expect(screen.getByText("Turns 'qty' into a whole number.")).toBeInTheDocument();
    expect(screen.getByText('def transform(rows): ...')).toBeInTheDocument();

    const nothing = { ...PENDING, repair: { ...PENDING.repair, effect: 'Changes nothing: AURA has no repair.', changes_data: false } };
    rerender(<HealingQueueApprovals state="ok" healing={[nothing]} pendingCount={1} decideHeal={decideHeal} />);
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument();
    expect(screen.queryByText('passed its test run')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm dismiss' }));
    expect(decideHeal).toHaveBeenCalledExactlyOnceWith(nothing, false);
  });

  // BUG-728: it said "nothing waiting" before the queue was read, and when it could not be read.
  it('calls the queue empty only once it was read', () => {
    const { container, rerender } = render(<HealingQueueApprovals state="loading" healing={[]} pendingCount={0} decideHeal={vi.fn()} />);
    expect(container).toHaveTextContent('Loading…');
    expect(container).not.toHaveTextContent(/nothing/i);

    rerender(<HealingQueueApprovals state="error" healing={[]} pendingCount={0} decideHeal={vi.fn()} />);
    expect(container).toHaveTextContent('The queue could not be read.');
    expect(container).not.toHaveTextContent(/nothing/i);

    rerender(<HealingQueueApprovals state="ok" healing={[]} pendingCount={0} decideHeal={vi.fn()} />);
    expect(container).toHaveTextContent('nothing waiting');
    expect(container).toHaveTextContent('Nothing to decide.');
  });
});
