/* Workbench (Claude Design port) — boot → cockpit flow + panel smoke.
   Auth is the real /login upstream (ProtectedRoute); the Workbench itself has
   no inner login and boots straight in. Panels carry NO dummy data:
   everything comes from (mocked) real services. */
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, expect, it, vi, beforeEach } from 'vitest';

vi.mock('../services/api', () => ({
  API_BASE_URL: 'http://test/api/v1',
  chatService: { streamMessage: vi.fn().mockResolvedValue(undefined) },
  authService: { login: vi.fn() },
  getAuthToken: () => 'test-token',
  authFetch: (url: string, init: RequestInit = {}) =>
    fetch(url, { ...init, headers: { ...(init.headers as Record<string, string>), Authorization: 'Bearer test-token' } }),
  getCurrentWorkspaceId: () => 'default',
  analyticsService: {
    getQueryHistory: vi.fn().mockResolvedValue([
      { timestamp: '2026-07-02T09:41:00', query: 'SELECT 1', engine: 'DuckDB', status: 'completed' },
    ]),
  },
  APPROVAL_DAYS: 90,
  healingService: {
    pending: vi.fn().mockResolvedValue([
      { id: 'rec-1', drift_event_id: 'drift-9', source_id: 'orders.customer_id', status: 'pending',
        diagnosis: 'schema rename drift', generation_method: 'template', validation_passed: true,
        effect: "Renames 'cust' to 'customer_id'.", changes_data: true, shim_code: 'def transform(rows): ...' },
    ]),
    approve: vi.fn().mockResolvedValue({ status: 'ok' }),
    reject: vi.fn().mockResolvedValue({ status: 'ok' }),
  },
  streamingService: { list: vi.fn().mockResolvedValue({ pipelines: [{ name: 'p1', state: 'running' }], total: 1 }) },
  systemService: { health: vi.fn().mockResolvedValue({ services: { api_gateway: { status: 'healthy' }, uasr: { status: 'healthy' } } }) },
  uploadService: { getUploadedFiles: vi.fn().mockResolvedValue([{ filename: 'a.csv', size: 1, modified: '' }]) },
}));

/* The classic-page registry is mocked so jsdom doesn't load every page chunk;
   integration of the real pages is covered by their own suites. */
vi.mock('./viewRegistry', () => ({
  VIEW_REGISTRY: { Dashboards: { component: () => null } },
  PAGE_ID_TO_NAV: {},
}));
vi.mock('./views', () => ({
  ViewHost: ({ nav }: { nav: string }) => <div data-testid="wb-view">mounted:{nav}</div>,
}));

import { chatService, healingService, streamingService, systemService } from '../services/api';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import Workbench from './Workbench';

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = String(url);
    if (u.includes('/audit/ledger/verify')) return { ok: true, json: async () => ({ ok: true, count: 42, merkle_root: 'abcd'.repeat(16) }) } as Response;
    if (u.endsWith('/health')) return { ok: true, json: async () => ({ status: 'healthy', checks: { db: 'ok', data_dir: 'ok' } }) } as Response;
    if (u.includes('/audit/financial/demo')) return { ok: true, json: async () => ({ record_hash: 'f'.repeat(64), n_findings: 9, materiality_threshold: 12345, signature_status: 'signed' }) } as Response;
    return { ok: false, json: async () => ({}) } as Response;
  }));
});

const boot = async () => {
  render(<MemoryRouter><Workbench /></MemoryRouter>);
  await act(async () => { vi.advanceTimersByTime(420 * 7); });
};

describe('Workbench', () => {
  it('boots straight into the cockpit — there is no inner login screen', async () => {
    vi.useFakeTimers();
    render(<MemoryRouter><Workbench /></MemoryRouter>);
    // The mock login is gone; ProtectedRoute owns auth one level up, so the
    // Workbench only ever mounts authenticated and boots directly.
    expect(screen.queryByTestId('wb-login')).not.toBeInTheDocument();
    await act(async () => { vi.advanceTimersByTime(420 * 7); });
    expect(screen.getByTestId('wb-app')).toBeInTheDocument();
    vi.useRealTimers();
  });

  it('selecting Terminal navigates to the full-screen terminal route', async () => {
    vi.useFakeTimers();
    render(
      <MemoryRouter initialEntries={['/workbench']}>
        <Routes>
          <Route path="/workbench" element={<Workbench />} />
          <Route path="/app/terminal" element={<div data-testid="terminal-route">terminal</div>} />
        </Routes>
      </MemoryRouter>,
    );
    await act(async () => { vi.advanceTimersByTime(420 * 7); });
    fireEvent.click(screen.getByText('Terminal'));
    expect(screen.getByTestId('terminal-route')).toBeInTheDocument();
    vi.useRealTimers();
  });

  it('cockpit renders every board panel from real (mocked) services', async () => {
    vi.useFakeTimers();
    await boot();
    for (const id of ['wb-stats', 'wb-chat', 'wb-cf', 'wb-healing', 'wb-pipes', 'wb-lineage', 'wb-history', 'wb-feed']) {
      expect(screen.getByTestId(id)).toBeInTheDocument();
    }
    vi.useRealTimers();
  });

  it('the cockpit shell is height-bounded so only the main column scrolls', async () => {
    vi.useFakeTimers();
    await boot();
    const app = screen.getByTestId('wb-app');
    expect(app.className).toContain('h-screen');
    expect(app.className).toContain('overflow-hidden');
    vi.useRealTimers();
  });

  it('healing approve calls the REAL S41 service and says what happens next', async () => {
    vi.useFakeTimers();
    await boot();
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await act(async () => { fireEvent.click(approve); });
    await act(async () => { fireEvent.click(screen.getByText('Confirm approve')); });
    expect(healingService.approve).toHaveBeenCalledWith(expect.objectContaining({ id: 'rec-1' }), 'workbench-ui');
    expect(screen.getByText('✓ Approved: it runs on every new batch')).toBeInTheDocument();
    vi.useRealTimers();
  });

  // BUG-727: a proposal is approved for a limited time, not for every new batch.
  it('says how long the approval of a proposal lasts', async () => {
    vi.useFakeTimers();
    vi.mocked(healingService.pending).mockResolvedValueOnce([{
      id: 'prop-1', drift_event_id: 'prop-1', source_id: '6f0c::pipeline:p1:orders', status: 'pending', diagnosis: 'the unit changed',
      effect: "Divides 'amount' by 100.", changes_data: true, shim_code: null, generation_method: 'proposal', validation_passed: null,
      post_kl_divergence: null, decided_by: null, decision_note: null, decided_at: null, created_at: null,
      proposal: { rows_held: 600 } as never,
    }]);
    await boot();
    expect(screen.getByText('600 rows held')).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })); });
    await act(async () => { fireEvent.click(screen.getByText('Confirm approve')); });
    expect(healingService.approve).toHaveBeenCalledWith(expect.objectContaining({ id: 'prop-1' }), 'workbench-ui');
    expect(screen.getByText('✓ Approved for 90 days')).toBeInTheDocument();
    vi.useRealTimers();
  });

  // BUG-148: Workbench used to render every toast — including failures —
  // through its own bottom-center component, which unconditionally showed a
  // green ✓ regardless of the message. It now renders through the shared
  // ToastContext queue, which picks a real error variant.
  it('a failed healing decision surfaces a real error toast, not a fake success checkmark', async () => {
    vi.useFakeTimers();
    vi.mocked(healingService.approve).mockRejectedValueOnce(new Error('service unreachable'));
    await boot();
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await act(async () => { fireEvent.click(approve); });
    await act(async () => { fireEvent.click(screen.getByText('Confirm approve')); });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Decision failed');
    expect(alert).toHaveTextContent('service unreachable');
    // The error variant's icon dot — never the success green.
    expect(alert.querySelector('.bg-danger')).toBeInTheDocument();
    expect(alert.querySelector('.bg-signal')).not.toBeInTheDocument();
    vi.useRealTimers();
  });

  it('stats bar shows live ledger + health values, not seeds', async () => {
    vi.useFakeTimers();
    await boot();
    const stats = screen.getByTestId('wb-stats');
    expect(stats).toHaveTextContent('2/2');   // services from the system health fixture
    expect(stats).toHaveTextContent('42');    // ledger records from verify fixture
    expect(screen.getByText('ALL SYSTEMS VERIFIED')).toBeInTheDocument();
    vi.useRealTimers();
  });

  // BUG-642: the gateway's own checks (database, data folder) were counted as the services.
  it('names a service that is not healthy, and does not call all systems verified', async () => {
    vi.useFakeTimers();
    vi.mocked(systemService.health).mockResolvedValueOnce({ services: { api_gateway: { status: 'healthy' }, uasr: { status: 'down' } } } as never);
    await boot();
    expect(screen.getByTestId('wb-stats')).toHaveTextContent('1/2uasr not healthy');
    expect(screen.getByTestId('wb-radar-services')).toHaveTextContent('api_gatewayhealthyuasrnot healthy');
    expect(screen.getByText('1 SERVICE NOT HEALTHY')).toBeInTheDocument();
    expect(screen.queryByText('ALL SYSTEMS VERIFIED')).not.toBeInTheDocument();
    vi.useRealTimers();
  });

  it('stops calling services healthy when their report can no longer be read', async () => {
    vi.useFakeTimers();
    await boot();
    vi.mocked(systemService.health).mockRejectedValueOnce(new Error('Internal Server Error'));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.getByTestId('wb-stats')).not.toHaveTextContent('2/2');
    expect(screen.getByTestId('wb-radar-services')).toHaveTextContent('api_gatewayunknownuasrunknown');
    expect(screen.queryByText('ALL SYSTEMS VERIFIED')).not.toBeInTheDocument();
    vi.useRealTimers();
  });

  it('a registered nav mounts the full classic module inside the shell', async () => {
    vi.useFakeTimers();
    await boot();
    fireEvent.click(screen.getByText('Dashboards'));
    expect(screen.getByTestId('wb-view')).toHaveTextContent('mounted:Dashboards');
    expect(screen.queryByTestId('wb-stub')).not.toBeInTheDocument();
    vi.useRealTimers();
  });

  // BUG-517: the palette entry navigated to Counterfactuals while running the
  // forensic demo audit, whose progress and signed result render only on the
  // Cockpit -- the user landed on an unrelated page with no visible result.
  it('the palette audit command stays on the Cockpit, where its result renders', async () => {
    vi.useFakeTimers();
    await boot();
    fireEvent.click(screen.getByText('Dashboards'));
    expect(screen.queryByTestId('wb-cf')).not.toBeInTheDocument();
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    fireEvent.change(screen.getByRole('combobox', { name: 'Command palette' }), { target: { value: 'audit' } });
    const cmd = screen.getByRole('option', { name: /^Run .*audit/i });
    expect(cmd.textContent).not.toMatch(/counterfactual/i);
    await act(async () => { fireEvent.click(cmd); });
    expect(screen.getByTestId('wb-cf')).toBeInTheDocument();
    expect(screen.queryByTestId('wb-stub')).not.toBeInTheDocument();
    vi.useRealTimers();
  });

  // NB: VIEW_REGISTRY is mocked above down to a single 'Dashboards' entry, so
  // ANY other nav name exercises the fallback here — including ones that are
  // registered for real in production (Scheduler now is). This tests the stub
  // mechanism, not the real registry's coverage.
  it('an unregistered nav still gets the honest stub', async () => {
    vi.useFakeTimers();
    await boot();
    fireEvent.click(screen.getByText('Scheduler'));
    expect(screen.getByTestId('wb-stub')).toBeInTheDocument();
    vi.useRealTimers();
  });

  // BUG-028: streamMessage's caught error was collapsed into one hardcoded
  // "Commander offline" message regardless of cause — a 401 told the user to
  // "connect a gateway" instead of to re-authenticate. Assert the two failure
  // modes now produce genuinely different copy.
  describe('Ask AURA chat error branching (BUG-028)', () => {
    const ask = async (question: string) => {
      const input = screen.getByPlaceholderText('Ask a question about your data') as HTMLInputElement;
      fireEvent.change(input, { target: { value: question } });
      fireEvent.keyDown(input, { key: 'Enter' });
      await act(async () => {});
    };

    it('a 401 from streamMessage tells the user to re-authenticate', async () => {
      vi.useFakeTimers();
      vi.mocked(chatService.streamMessage).mockRejectedValueOnce(new Error('stream failed: 401'));
      await boot();
      await ask('what changed last week?');
      expect(await screen.findByText(/session has expired.*sign in again/i)).toBeInTheDocument();
      vi.useRealTimers();
    });

    it('a network failure (no status) tells the user the gateway is offline', async () => {
      vi.useFakeTimers();
      vi.mocked(chatService.streamMessage).mockRejectedValueOnce(new TypeError('Failed to fetch'));
      await boot();
      await ask('what changed last week?');
      expect(await screen.findByText(/Could not reach AURA/i)).toBeInTheDocument();
      vi.useRealTimers();
    });

    it('401 and network-failure messages are different', async () => {
      vi.useFakeTimers();
      vi.mocked(chatService.streamMessage).mockRejectedValueOnce(new Error('stream failed: 401'));
      await boot();
      await ask('q1');
      const authMsg = (await screen.findByText(/session has expired/i)).textContent;

      vi.mocked(chatService.streamMessage).mockRejectedValueOnce(new TypeError('Failed to fetch'));
      await ask('q2');
      const offlineMsg = (await screen.findByText(/Could not reach AURA/i)).textContent;

      expect(authMsg).not.toEqual(offlineMsg);
      vi.useRealTimers();
    });
  });

  // BUG-255: a failed read used to render as healthy or empty data.
  describe('stat tiles do not present a failed read as good news (BUG-255)', () => {
    it('an unreadable healing queue is "queue unavailable", not "0 · queue clear"', async () => {
      vi.useFakeTimers();
      vi.mocked(healingService.pending).mockRejectedValue(new Error('503'));
      await boot();
      const stats = screen.getByTestId('wb-stats');
      expect(stats).toHaveTextContent('queue unavailable');
      expect(stats).not.toHaveTextContent('queue clear');
      vi.mocked(healingService.pending).mockResolvedValue([]);
      vi.useRealTimers();
    });

    it('a failed first pipelines poll is "unavailable", not an endless skeleton or "none defined"', async () => {
      vi.useFakeTimers();
      vi.mocked(streamingService.list).mockRejectedValue(new Error('503'));
      await boot();
      const stats = screen.getByTestId('wb-stats');
      expect(stats).toHaveTextContent('unavailable');
      expect(stats).not.toHaveTextContent('none defined');
      vi.mocked(streamingService.list).mockResolvedValue({ pipelines: [], total: 0 } as never);
      vi.useRealTimers();
    });

    it('an HTTP error from the ledger check is not reported as the service being offline', async () => {
      vi.useFakeTimers();
      vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        const u = String(url);
        if (u.includes('/audit/ledger/verify')) return { ok: false, status: 500, json: async () => ({}) } as Response;
        if (u.endsWith('/health')) return { ok: true, json: async () => ({ status: 'healthy' }) } as Response;
        return { ok: false, status: 404, json: async () => ({}) } as Response;
      }));
      await boot();
      const stats = screen.getByTestId('wb-stats');
      expect(stats).toHaveTextContent('ledger check failed (HTTP 500)');
      expect(stats).not.toHaveTextContent('ledger service offline');
      vi.useRealTimers();
    });
  });
});

// BUG-398: a failed GET /files left the Datasets tile on its loading skeleton forever.
describe('Workbench datasets tile', () => {
  it('says "unavailable" when the file listing fails', async () => {
    const { uploadService } = await import('../services/api');
    (uploadService.getUploadedFiles as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('boom'));
    vi.useFakeTimers();
    await boot();
    await act(async () => { await Promise.resolve(); });
    const tile = screen.getByText('Datasets loaded').closest('div')!.parentElement!;
    expect(tile.textContent).toMatch(/unavailable/i);
    vi.useRealTimers();
  });
});

// BUG-393: the cockpit read the history response as an array (or a .history key),
// but GET /query-history answers {success, queries, total}; nothing ever showed.
describe('Workbench query history', () => {
  it('shows saved history from the real response shape', async () => {
    const { analyticsService } = await import('../services/api');
    (analyticsService.getQueryHistory as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      success: true, total: 1,
      queries: [{ id: 'q1', prompt: 'Revenue by region', sql: 'select 1', status: 'success', rows: 4, executionTime: 1500, timestamp: '2026-08-22T09:41:00Z' }],
    });
    vi.useFakeTimers();
    await boot();
    await act(async () => { await Promise.resolve(); });
    expect(screen.getAllByText(/Revenue by region/).length).toBeGreaterThan(0);
    vi.useRealTimers();
  });
});
