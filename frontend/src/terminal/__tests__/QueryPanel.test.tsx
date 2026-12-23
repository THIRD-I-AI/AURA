import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

const { sendMessage, cockpit } = vi.hoisted(() => ({
  sendMessage: vi.fn(),
  cockpit: { activeDataset: 'sales.csv' as string | null, setActiveDataset: () => {} },
}));
vi.mock('../../services/api', () => ({ chatService: { sendMessage: (...a: unknown[]) => sendMessage(...a) } }));
vi.mock('../CockpitProvider', () => ({ useCockpit: () => cockpit }));

import QueryPanel from '../panels/QueryPanel';

beforeAll(() => {
  // Recharts' ResponsiveContainer measures the parent via ResizeObserver,
  // which jsdom doesn't ship. Stub a minimal implementation.
  if (typeof ResizeObserver === 'undefined') {
    (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
});

afterEach(() => {
  sendMessage.mockReset();
  cockpit.activeDataset = 'sales.csv';
});

describe('QueryPanel', () => {
  it('sends the prompt scoped to the active dataset and renders the SQL + rows', async () => {
    sendMessage.mockResolvedValue({
      job_id: 'j1', status: 'Success', final_query: 'SELECT 1',
      execution_result: { success: true, columns: ['n'], rows: [[1]] },
    });
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    fireEvent.change(screen.getByTestId('query-input'), { target: { value: 'total revenue' } });
    fireEvent.click(screen.getByTestId('query-run'));
    await waitFor(() => expect(sendMessage).toHaveBeenCalledWith('total revenue', { uploadedFile: 'sales.csv' }));
    expect(await screen.findByText('SELECT 1')).toBeInTheDocument();
  });

  it('renders the chart from a real chart_spec (BUG-134: chart pipeline was wired end-to-end but never rendered)', async () => {
    sendMessage.mockResolvedValue({
      job_id: 'j2', status: 'Success', final_query: 'SELECT region, revenue FROM sales',
      execution_result: {
        success: true,
        columns: ['region', 'revenue'],
        rows: [['east', 10], ['west', 20]],
        data: [{ region: 'east', revenue: 10 }, { region: 'west', revenue: 20 }],
        chart_spec: { type: 'bar', x: 'region', y: 'revenue', title: 'Revenue by region' },
      },
    });
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    fireEvent.change(screen.getByTestId('query-input'), { target: { value: 'revenue by region' } });
    fireEvent.click(screen.getByTestId('query-run'));
    expect(await screen.findByText(/revenue by region/i)).toBeInTheDocument();
  });

  it('surfaces a DPC mismatch warning (BUG-137)', async () => {
    sendMessage.mockResolvedValue({
      job_id: 'j3', status: 'Success', final_query: 'SELECT SUM(revenue) FROM sales',
      execution_result: {
        success: true,
        columns: ['total'],
        rows: [[42]],
        verification: {
          status: 'mismatch', verified: false,
          reason: 'pandas independently computed 40, not 42',
          method: 'dual_paradigm_pandas',
        },
      },
    });
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    fireEvent.change(screen.getByTestId('query-input'), { target: { value: 'total revenue' } });
    fireEvent.click(screen.getByTestId('query-run'));
    expect(await screen.findByText(/second calculation disagrees/i)).toBeInTheDocument();
  });

  it('prompts to pick a dataset and does not query when none is active', async () => {
    cockpit.activeDataset = null;
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    expect(screen.getByTestId('query-context')).toHaveTextContent('No dataset selected');
    fireEvent.change(screen.getByTestId('query-input'), { target: { value: 'total revenue' } });
    fireEvent.click(screen.getByTestId('query-run'));
    expect(sendMessage).not.toHaveBeenCalled();
    expect(screen.getByText(/Select a dataset/i)).toBeInTheDocument();
  });

  it('BUG-326: a second Enter while a query runs does not send it again', async () => {
    let finish!: (v: unknown) => void;
    sendMessage.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    const input = screen.getByTestId('query-input');
    fireEvent.change(input, { target: { value: 'total revenue' } });

    fireEvent.keyDown(input, { key: 'Enter' });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(sendMessage).toHaveBeenCalledTimes(1);
    finish({ job_id: 'j1', status: 'Success', final_query: 'SELECT 1', execution_result: { success: true, columns: ['n'], rows: [[1]] } });
    expect(await screen.findByText('SELECT 1')).toBeInTheDocument();

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(sendMessage).toHaveBeenCalledTimes(2);
  });
});

describe('QueryPanel failures reported as HTTP 200 (BUG-425)', () => {
  const ask = () => {
    render(<QueryPanel api={{} as never} params={{} as never} containerApi={{} as never} />);
    fireEvent.change(screen.getByTestId('query-input'), { target: { value: 'total revenue' } });
    fireEvent.click(screen.getByTestId('query-run'));
  };

  it('shows the reason when SQL generation fails', async () => {
    sendMessage.mockResolvedValue({
      job_id: 'j1', status: 'Error', final_query: null, execution_result: null,
      error_message: 'SQL generation failed: the model is rate-limited.',
    });
    ask();
    expect(await screen.findByText(/the model is rate-limited/)).toBeInTheDocument();
  });

  it('shows the execution error when the query itself fails', async () => {
    sendMessage.mockResolvedValue({
      job_id: 'j1', status: 'Success', final_query: 'SELECT nope',
      execution_result: { success: false, error: 'Column "nope" does not exist', columns: [], rows: [] },
    });
    ask();
    expect(await screen.findByText(/Column "nope" does not exist/)).toBeInTheDocument();
  });

  it('shows a message-only reply', async () => {
    sendMessage.mockResolvedValue({ job_id: 'j1', status: 'Conversational', message: 'Hello there.' });
    ask();
    expect(await screen.findByTestId('query-message')).toHaveTextContent('Hello there.');
  });
});
