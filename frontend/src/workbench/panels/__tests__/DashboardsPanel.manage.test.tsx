import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../../services/api', () => ({
  dashboardService: { list: vi.fn(), create: vi.fn(), remove: vi.fn(), render: vi.fn(), get: vi.fn(), update: vi.fn() },
  savedQueryService: { list: vi.fn() },
}));

import { dashboardService, savedQueryService, type DashboardRender } from '../../../services/api';
import DashboardsPanel from '../DashboardsPanel';

const list = vi.mocked(dashboardService.list);
const create = vi.mocked(dashboardService.create);
const remove = vi.mocked(dashboardService.remove);
const renderDash = vi.mocked(dashboardService.render);
const get = vi.mocked(dashboardService.get);
const update = vi.mocked(dashboardService.update);
const listQueries = vi.mocked(savedQueryService.list);

const dash = (id: string, name: string) => ({ id, name, description: null, tiles: [{ id: 't1' }] }) as never;
const tile = (over: Record<string, unknown> = {}) => ({
  tile_id: 't1', saved_query_id: 'q1', title: 'Revenue', chart_type: 'table', status: 'success',
  columns: ['region', 'total'], rows: [['EU', 10], ['US', null]], row_count: 2, execution_time_ms: 1, ...over,
});
const rendering = (id: string, tiles: unknown[]): DashboardRender =>
  ({ success: true, dashboard_id: id, rendered_at: '2026-10-01T00:00:00Z', tiles }) as DashboardRender;

// BUG-257: the panel was list-only; create / render / delete had no UI.
describe('DashboardsPanel: create, open and delete dashboards (BUG-257)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    list.mockResolvedValue([]);
  });

  it('creates a dashboard with one tile per picked saved query', async () => {
    listQueries.mockResolvedValue([{ id: 'q1', name: 'Revenue' }, { id: 'q2', name: 'Churn' }] as never);
    create.mockResolvedValue(dash('d1', 'Weekly') as never);
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await screen.findByText('No dashboards yet');

    await user.click(screen.getByRole('button', { name: /new dashboard/i }));
    await user.type(screen.getByLabelText('Name'), 'Weekly');
    await user.click(await screen.findByLabelText('Churn'));
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    await user.click(screen.getByRole('button', { name: 'Create dashboard' }));

    await waitFor(() => expect(create).toHaveBeenCalledWith({
      name: 'Weekly', description: undefined,
      tiles: [{ saved_query_id: 'q2', title: 'Churn', chart_type: 'auto' }],
    }));
    expect(await screen.findByTestId('dashboard-tile')).toHaveTextContent('Weekly');
  });

  it('requires a name, and says so when saved queries cannot be loaded', async () => {
    listQueries.mockRejectedValue(new Error('down'));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await screen.findByText('No dashboards yet');
    await user.click(screen.getByRole('button', { name: /new dashboard/i }));
    expect(await screen.findByText('Could not load saved queries.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Create dashboard' }));
    expect(screen.getByText('A dashboard needs a name.')).toBeInTheDocument();
    expect(create).not.toHaveBeenCalled();
  });

  it('opens a dashboard and shows each tile honestly: rows, errors, missing queries, truncation', async () => {
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    renderDash.mockResolvedValue(rendering('d1', [
      tile({ truncated: true }),
      tile({ tile_id: 't2', title: 'Broken', status: 'error', error: 'no such table', columns: [], rows: [] }),
      tile({ tile_id: 't3', title: 'Gone', status: 'missing', columns: [], rows: [] }),
    ]));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Open Weekly' }));

    const ok = await screen.findByTestId('dashboard-render-tile-t1');
    expect(within(ok).getByRole('columnheader', { name: 'region' })).toBeInTheDocument();
    expect(within(ok).getByText('EU')).toBeInTheDocument();
    expect(within(ok).getByText('—')).toBeInTheDocument(); // null cell
    expect(within(ok).getByText(/showing the first 2 rows/i)).toBeInTheDocument();
    expect(screen.getByTestId('dashboard-render-tile-t2')).toHaveTextContent('no such table');
    expect(screen.getByTestId('dashboard-render-tile-t3')).toHaveTextContent(/no longer exists/);
  });

  it('shows STRUCT/MAP and LIST cells as JSON, not [object Object] or 1,2,3 (BUG-493)', async () => {
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    renderDash.mockResolvedValue(rendering('d1', [
      tile({ columns: ['s', 'l'], rows: [[{ a: 1, b: 'x' }, [1, 2, 3]]] }),
    ]));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Open Weekly' }));

    const ok = await screen.findByTestId('dashboard-render-tile-t1');
    const struct = within(ok).getByText('{"a":1,"b":"x"}');
    expect(struct).toHaveAttribute('title', '{"a":1,"b":"x"}');
    expect(within(ok).getByText('[1,2,3]')).toHaveAttribute('title', '[1,2,3]');
    expect(ok).not.toHaveTextContent('[object Object]');
  });

  it('a render failure is an error with Retry, not an empty dashboard', async () => {
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    renderDash.mockRejectedValueOnce(new Error('500')).mockResolvedValueOnce(rendering('d1', [tile()]));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Open Weekly' }));
    expect(await screen.findByText('Could not render "Weekly".')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByTestId('dashboard-render-tile-t1')).toBeInTheDocument();
  });

  it('a slower earlier open does not overwrite the dashboard opened after it', async () => {
    list.mockResolvedValue([dash('d1', 'First'), dash('d2', 'Second')]);
    let resolveFirst: (v: DashboardRender) => void = () => undefined;
    renderDash.mockImplementation((id: string) =>
      id === 'd1'
        ? new Promise<DashboardRender>((res) => { resolveFirst = res; })
        : Promise.resolve(rendering('d2', [tile({ tile_id: 'second-tile' })])));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Open First' }));
    await user.click(screen.getByRole('button', { name: 'Open Second' }));
    expect(await screen.findByTestId('dashboard-render-tile-second-tile')).toBeInTheDocument();

    resolveFirst(rendering('d1', [tile({ tile_id: 'first-tile' })]));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId('dashboard-render-tile-first-tile')).not.toBeInTheDocument();
    expect(screen.getByTestId('dashboard-render-tile-second-tile')).toBeInTheDocument();
  });

  it('deletes only after a confirming click', async () => {
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    remove.mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Delete Weekly' }));
    expect(remove).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith('d1'));
  });
});

// BUG-734: every tile was a table, whatever its data, and nothing on the screen could change that.
describe('DashboardsPanel: how a tile is drawn (BUG-734)', () => {
  const stored = (...tiles: { q: string; form: string }[]) =>
    ({ id: 'd1', name: 'Weekly', tiles: tiles.map(({ q, form }, i) => ({ id: `new${i}`, saved_query_id: q, title: q, chart_type: form })) }) as never;
  const byRegion = (over: Record<string, unknown> = {}) => tile({ title: 'q1', rows: [['EU', 10], ['US', 30]], ...over });
  const figure = (over: Record<string, unknown> = {}) => tile({ tile_id: 't2', saved_query_id: 'q2', title: 'q2', columns: ['orders'], rows: [[1707]], ...over });

  const openWith = async (...tiles: unknown[]) => {
    renderDash.mockResolvedValue(rendering('d1', tiles));
    const user = userEvent.setup();
    render(<DashboardsPanel />);
    await user.click(await screen.findByRole('button', { name: 'Open Weekly' }));
    await screen.findByTestId('dashboard-render-tile-t1');
    return user;
  };
  const pressed = (name: string) => screen.getByRole('button', { name: `Show as ${name}`, pressed: true });

  beforeEach(() => {
    vi.clearAllMocks();
    list.mockResolvedValue([dash('d1', 'Weekly')]);
    update.mockResolvedValue(stored());
  });

  it('draws the form that fits, offers only forms that fit, and saves the one picked for its tile alone', async () => {
    get.mockResolvedValue(stored({ q: 'q1', form: 'auto' }, { q: 'q2', form: 'kpi' }));
    const user = await openWith(byRegion({ chart_type: 'auto' }), figure({ chart_type: 'kpi' }));
    expect(screen.getByTestId('dashboard-render-tile-t2')).toHaveTextContent('1,707');
    const bars = screen.getByTestId('dashboard-render-tile-t1');
    expect(within(bars).getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Show as bars', 'Show as a table']);
    expect(within(bars).getByRole('rowheader', { name: 'EU' })).toBeInTheDocument();

    await user.click(within(bars).getByRole('button', { name: 'Show as a table' }));
    expect(within(bars).getByRole('cell', { name: 'EU' })).toBeInTheDocument();
    await waitFor(() => expect(update).toHaveBeenCalledWith('d1', { tiles: [
      { saved_query_id: 'q1', title: 'q1', chart_type: 'table' }, { saved_query_id: 'q2', title: 'q2', chart_type: 'kpi' },
    ] }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('turns a dashboard from before there were charts into charts with one click', async () => {
    get.mockResolvedValue(stored({ q: 'q1', form: 'table' }, { q: 'q2', form: 'table' }, { q: 'q3', form: 'table' }));
    const raw = tile({ tile_id: 't3', saved_query_id: 'q3', title: 'q3', columns: ['note'], rows: [['a'], ['b']] });
    const user = await openWith(byRegion(), figure(), raw);
    expect(screen.queryByRole('rowheader')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Draw charts' }));
    expect(screen.getByRole('rowheader', { name: 'EU' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Draw charts' })).not.toBeInTheDocument();
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][1].tiles!.map((t) => t.chart_type)).toEqual(['auto', 'auto', 'table']);
  });

  it('does not offer that where somebody has already chosen, or where there is nothing to draw', async () => {
    await openWith(byRegion(), figure({ chart_type: 'auto' }));
    expect(screen.queryByRole('button', { name: 'Draw charts' })).not.toBeInTheDocument();
  });

  it('keeps tiles that somebody else added since, and does not overwrite another tile in the same place', async () => {
    get.mockResolvedValueOnce(stored({ q: 'q1', form: 'auto' }, { q: 'q9', form: 'line' }));
    const user = await openWith(byRegion({ chart_type: 'auto' }));
    await user.click(screen.getByRole('button', { name: 'Show as a table' }));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update.mock.calls[0][1].tiles!.map((t) => [t.saved_query_id, t.chart_type])).toEqual([['q1', 'table'], ['q9', 'line']]);

    get.mockResolvedValueOnce(stored({ q: 'q9', form: 'line' }, { q: 'q1', form: 'table' }));
    await user.click(screen.getByRole('button', { name: 'Show as bars' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/not saved/i);
    expect(update).toHaveBeenCalledTimes(1);
    expect(pressed('bars')).toBeInTheDocument();
  });

  it('says so when a choice was not saved, until one is', async () => {
    get.mockRejectedValueOnce(new Error('500')).mockResolvedValue(stored({ q: 'q1', form: 'auto' }));
    const user = await openWith(byRegion({ chart_type: 'auto' }));
    await user.click(screen.getByRole('button', { name: 'Show as a table' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/not saved/i);
    expect(pressed('a table')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Show as bars' }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
  });
});
