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
  state: 'pending',
};

// BUG-106: Approve/Reject used to be plain <div onClick> with no role,
// tabIndex, or keyboard handler — unreachable by keyboard/screen-reader
// users for a safety-critical HITL approval gate on autonomous deploys.
describe('HealingQueueApprovals', () => {
  it('renders Approve/Reject as real, keyboard-reachable buttons', () => {
    render(<HealingQueueApprovals healing={[PENDING]} pendingCount={1} decideHeal={vi.fn()} />);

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
    render(<HealingQueueApprovals healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(decideHeal).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /confirm approve/i }));
    expect(decideHeal).toHaveBeenCalledExactlyOnceWith('h1', true);
  });

  it('Reject only arms the decision; Confirm reject commits it', () => {
    const decideHeal = vi.fn();
    render(<HealingQueueApprovals healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: /^reject$/i }));
    expect(decideHeal).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /confirm reject/i }));
    expect(decideHeal).toHaveBeenCalledExactlyOnceWith('h1', false);
  });

  it('Cancel backs out without deciding and restores the original buttons', () => {
    const decideHeal = vi.fn();
    render(<HealingQueueApprovals healing={[PENDING]} pendingCount={1} decideHeal={decideHeal} />);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));

    expect(decideHeal).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument();
  });

  // BUG-643: a decision is a database row with a name and a time. Nothing signs it.
  it('claims no signature, before or while deciding', () => {
    const { container } = render(<HealingQueueApprovals healing={[PENDING]} pendingCount={1} decideHeal={vi.fn()} />);
    expect(container).toHaveTextContent('Each decision is saved with your name and the time.');
    expect(container).not.toHaveTextContent(/\bsign|WORM/i);

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(container).toHaveTextContent('Run this repair on every new batch from this source?');
    expect(container).not.toHaveTextContent(/\bsign|WORM/i);
  });
});
