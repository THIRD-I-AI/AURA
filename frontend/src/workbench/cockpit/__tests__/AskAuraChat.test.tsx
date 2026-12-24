import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { chatService } from '../../../services/api';
import { AskAuraChat } from '../AskAuraChat';

/**
 * BUG-133: Commander (POST /chat/stream) is off by default
 * (AURA_COMMANDER_ENABLED=false in aurabackend/shared/config.py) and 404s.
 * streamMessage's own docstring says callers should fall back to
 * sendMessage (POST /chat, always live) on that case, but the only caller
 * — this panel, which is the app's default landing view (Workbench.tsx
 * defaults nav to 'Cockpit') — never did. Every query rendered a static
 * "Commander offline" message with no SQL, no execution, no answer, in
 * the default configuration.
 */
async function ask(question = 'What is the total revenue?') {
  const user = userEvent.setup();
  render(<AskAuraChat pushFeed={vi.fn()} setHistory={vi.fn()} />);
  await user.type(screen.getByPlaceholderText(/ask a question about your data/i), question);
  await user.click(screen.getByRole('button', { name: /ask/i }));
}

describe('AskAuraChat commander fallback', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it('falls back to the gateway and shows a real answer when commander is disabled', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j1',
      status: 'Success',
      final_query: 'SELECT SUM(revenue) FROM sales',
      execution_result: {
        success: true,
        columns: ['total'],
        rows: [[42]],
        row_count: 1,
        conclusion: 'Total revenue is 42.',
      },
    } as never);

    await ask();

    await waitFor(() => {
      expect(screen.getByText('Total revenue is 42.')).toBeInTheDocument();
    });
    expect(screen.getByText(/SELECT SUM\(revenue\)/)).toBeInTheDocument();
    expect(screen.queryByText(/commander offline/i)).not.toBeInTheDocument();
  });

  it('shows a real error, not a fake offline message, when the fallback query itself fails', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j2',
      status: 'Error',
      error_message: 'SQL generation failed: table not found',
    } as never);

    await ask();

    await waitFor(() => {
      expect(screen.getByText(/table not found/i)).toBeInTheDocument();
    });
  });

  it('renders the chart from a real chart_spec on the fallback path (BUG-134)', async () => {
    if (typeof ResizeObserver === 'undefined') {
      (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      };
    }
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j3',
      status: 'Success',
      final_query: 'SELECT region, revenue FROM sales',
      execution_result: {
        success: true,
        columns: ['region', 'revenue'],
        rows: [['east', 10], ['west', 20]],
        data: [{ region: 'east', revenue: 10 }, { region: 'west', revenue: 20 }],
        row_count: 2,
        chart_spec: { type: 'bar', x: 'region', y: 'revenue', title: 'Revenue by region' },
      },
    } as never);

    await ask();

    await waitFor(() => {
      expect(screen.getByText(/revenue by region/i)).toBeInTheDocument();
    });
  });

  it('surfaces a DPC mismatch warning on the fallback path (BUG-137)', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j4',
      status: 'Success',
      final_query: 'SELECT SUM(revenue) FROM sales',
      execution_result: {
        success: true,
        columns: ['total'],
        rows: [[42]],
        row_count: 1,
        conclusion: 'Total revenue is 42.',
        verification: {
          status: 'mismatch',
          verified: false,
          reason: 'pandas independently computed 40, not 42',
          method: 'dual_paradigm_pandas',
        },
      },
    } as never);

    await ask();

    await waitFor(() => {
      expect(screen.getByText(/second calculation disagrees/i)).toBeInTheDocument();
    });
  });

  it('still shows the offline message for a genuine server error unrelated to commander being disabled', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('stream failed: 503'));
    vi.spyOn(chatService, 'sendMessage');

    await ask();

    await waitFor(() => {
      expect(screen.getByText(/temporarily unavailable/i)).toBeInTheDocument();
    });
    expect(chatService.sendMessage).not.toHaveBeenCalled();
  });
});

describe('AskAuraChat accessibility and busy state (BUG-140, BUG-144)', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it('exposes the input by an accessible name, not just its placeholder', () => {
    render(<AskAuraChat pushFeed={vi.fn()} setHistory={vi.fn()} />);
    expect(screen.getByRole('textbox', { name: 'Ask AURA' })).toBeInTheDocument();
  });

  it('disables the Ask button and marks it busy while a request is in flight', async () => {
    let release!: () => void;
    vi.spyOn(chatService, 'streamMessage').mockImplementation(
      () => new Promise<void>((resolve) => { release = resolve; }),
    );
    const user = userEvent.setup();
    render(<AskAuraChat pushFeed={vi.fn()} setHistory={vi.fn()} />);
    const button = screen.getByRole('button', { name: /^ask$/i });
    expect(button).toBeEnabled();

    await user.type(screen.getByRole('textbox', { name: 'Ask AURA' }), 'total revenue?');
    await user.click(button);

    await waitFor(() => expect(button).toBeDisabled());
    expect(button).toHaveAttribute('aria-busy', 'true');

    release();
    await waitFor(() => expect(button).toBeEnabled());
    expect(button).toHaveAttribute('aria-busy', 'false');
  });
});

type StreamEv = { event: string; data: Record<string, unknown> };
const streamEvents = (events: StreamEv[]) =>
  vi.spyOn(chatService, 'streamMessage').mockImplementation((async (_q: string, opts: { onEvent: (ev: StreamEv) => void }) => {
    for (const ev of events) opts.onEvent(ev);
  }) as never);

async function askWithHistory(question = 'What is the total revenue?') {
  const setHistory = vi.fn();
  const user = userEvent.setup();
  render(<AskAuraChat pushFeed={vi.fn()} setHistory={setHistory} />);
  await user.type(screen.getByPlaceholderText(/ask a question about your data/i), question);
  await user.click(screen.getByRole('button', { name: /ask/i }));
  await waitFor(() => expect(setHistory).toHaveBeenCalled());
  const updater = setHistory.mock.calls[0][0] as (h: { status: string }[]) => { status: string }[];
  return updater([])[0].status;
}

// BUG-516: the critic line was set by ANY tool_result (describe_table's row_count
// is the table size) and tool_error was ignored, so a failed run_sql showed
// "verified · 5000 rows · sandboxed" under it and the SQL error never appeared.
describe('AskAuraChat commander stream critic (BUG-516)', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it('does not show a describe_table result as verification of a failed run_sql', async () => {
    streamEvents([
      { event: 'tool_call', data: { name: 'list_tables', arguments: {} } },
      { event: 'tool_result', data: { name: 'list_tables', result: { tables: ['orders'] } } },
      { event: 'tool_call', data: { name: 'describe_table', arguments: { table: 'orders' } } },
      { event: 'tool_result', data: { name: 'describe_table', result: { table: 'orders', row_count: 5000 } } },
      { event: 'tool_call', data: { name: 'run_sql', arguments: { sql: 'SELECT bad_col FROM orders' } } },
      { event: 'tool_error', data: { name: 'run_sql', message: 'Binder Error: column bad_col not found' } },
      { event: 'text', data: { text: 'I could not run that query.' } },
    ]);
    await ask();
    await waitFor(() => expect(screen.getByText('I could not run that query.')).toBeInTheDocument());
    expect(screen.getByText(/SELECT bad_col FROM orders/)).toBeInTheDocument();
    expect(screen.queryByText(/^ran ·/)).not.toBeInTheDocument();
    expect(screen.getByText(/Binder Error: column bad_col not found/)).toBeInTheDocument();
  });

  it('shows a successful run_sql with its own row count, and claims no check that did not run', async () => {
    streamEvents([
      { event: 'tool_call', data: { name: 'describe_table', arguments: { table: 'orders' } } },
      { event: 'tool_result', data: { name: 'describe_table', result: { table: 'orders', row_count: 5000 } } },
      { event: 'tool_call', data: { name: 'run_sql', arguments: { sql: 'SELECT 1' } } },
      { event: 'tool_result', data: { name: 'run_sql', result: { columns: ['x'], rows: [[1]], row_count: 1 } } },
      { event: 'text', data: { text: 'One.' } },
    ]);
    await ask();
    await waitFor(() => expect(screen.getByText('ran · 1 rows · not cross-checked')).toBeInTheDocument());
  });
});

// BUG-518: history status was `sql ? 'executed' : 'answered'`, so a query whose
// SQL failed at execution was logged exactly like a successful one.
describe('AskAuraChat query history status (BUG-518)', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it('records a fallback query that failed at execution as failed, not executed', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j9',
      status: 'Error',
      final_query: 'SELECT bad_col FROM sales',
      error_message: 'Binder Error: column bad_col not found',
      execution_result: { success: false, error: 'Binder Error: column bad_col not found' },
    } as never);
    expect(await askWithHistory()).toBe('failed');
  });

  it('records a commander stream that ended in an error after run_sql as failed', async () => {
    streamEvents([
      { event: 'tool_call', data: { name: 'run_sql', arguments: { sql: 'SELECT 1' } } },
      { event: 'error', data: { kind: 'provider', message: 'provider down' } },
    ]);
    expect(await askWithHistory()).toBe('failed');
  });

  it('still records a successful fallback query as executed', async () => {
    vi.spyOn(chatService, 'streamMessage').mockRejectedValue(new Error('commander_disabled'));
    vi.spyOn(chatService, 'sendMessage').mockResolvedValue({
      job_id: 'j10',
      status: 'Success',
      final_query: 'SELECT 1',
      execution_result: { success: true, columns: ['x'], rows: [[1]], row_count: 1, conclusion: 'One.' },
    } as never);
    expect(await askWithHistory()).toBe('executed');
  });
});
