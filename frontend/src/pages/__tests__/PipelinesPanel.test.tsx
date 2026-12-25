import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi, beforeEach } from 'vitest';

vi.mock('../../services/api', () => ({
  APPROVAL_DAYS: 90,
  healingService: { endApproval: vi.fn() },
  etlService: {
    listSourceFiles: vi.fn().mockResolvedValue([]),
    previewSource: vi.fn().mockResolvedValue(null),
    execute: vi.fn().mockResolvedValue({}),
    getDownloadUrl: vi.fn(),
  },
  uploadService: {
    getUploadedFiles: vi.fn().mockResolvedValue([]),
  },
  pipelineService: {
    list: vi.fn().mockResolvedValue({ status: 'success', pipelines: [] }),
    get: vi.fn(),
    generate: vi.fn(),
    executeAsync: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    getDownloadUrl: vi.fn(),
    approveRepairProposal: vi.fn(),
  },
}));

// Mock the PipelineMonitor sub-component. A test sets ``monitor.result`` to have the
// monitor report that run summary as its SSE 'complete' event.
const monitor = vi.hoisted(() => ({ result: null as Record<string, unknown> | null }));
vi.mock('../../components/PipelineMonitor', async () => {
  const { useEffect } = await import('react');
  const Monitor = ({ onComplete }: { onComplete?: (r: Record<string, unknown>) => void }) => {
    useEffect(() => { if (monitor.result) onComplete?.(monitor.result); }, [onComplete]);
    return <div data-testid="pipeline-monitor">Monitor</div>;
  };
  return { default: Monitor, PipelineMonitor: Monitor };
});

import PipelinesPanel from '../PipelinesPanel';
import { etlService, healingService, pipelineService, uploadService } from '../../services/api';
import { ToastProvider } from '../../contexts/ToastContext';

// PipelinesPanel reads useToast() (BUG-148: unified onto the shared queue),
// so it needs a real provider in the tree, not a bare render.
function renderPanel() {
  return render(<ToastProvider><PipelinesPanel /></ToastProvider>);
}

describe('PipelinesPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders the page heading', () => {
    renderPanel();
    expect(screen.getByText('Data Pipeline Builder')).toBeInTheDocument();
  });

  it('renders tab buttons', () => {
    renderPanel();
    expect(screen.getByText('AI Pipeline')).toBeInTheDocument();
    expect(screen.getByText('Visual Builder')).toBeInTheDocument();
    expect(screen.getByText('Saved')).toBeInTheDocument();
  });

  it('renders KPI cards', () => {
    renderPanel();
    expect(screen.getByText('Source Files')).toBeInTheDocument();
    expect(screen.getByText('Pipeline Steps')).toBeInTheDocument();
  });

  // BUG-251: the source-file list came from a bare fetch() with no Authorization
  // header, so a signed-in user's uploads never reached the dropdown.
  it('lists source files through the authenticated client, data files only', async () => {
    const bareFetch = vi.fn();
    globalThis.fetch = bareFetch as unknown as typeof fetch;
    vi.mocked(uploadService.getUploadedFiles).mockResolvedValue([
      { filename: 'orders.csv', size: 1, modified: '' },
      { filename: 'notes.txt', size: 1, modified: '' },
      { filename: 'events.parquet', size: 1, modified: '' },
    ]);
    renderPanel();
    await waitFor(() => expect(screen.getByRole('option', { name: 'orders.csv' })).toBeInTheDocument());
    expect(screen.getByRole('option', { name: 'events.parquet' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'notes.txt' })).not.toBeInTheDocument();
    expect(bareFetch).not.toHaveBeenCalled();
  });

  it('tells the user when the file list cannot be loaded', async () => {
    vi.mocked(uploadService.getUploadedFiles).mockRejectedValue(new Error('HTTP 500'));
    renderPanel();
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your uploaded files');
  });
});

// BUG-395: a slower preview for the file selected first overwrote the preview of the
// file selected after it.
describe('PipelinesPanel source preview ordering (BUG-395)', () => {
  it('keeps the preview of the most recently selected file', async () => {
    const { etlService } = await import('../../services/api');
    const { fireEvent } = await import('@testing-library/react');
    (uploadService.getUploadedFiles as ReturnType<typeof vi.fn>).mockResolvedValue([
      { filename: 'first.csv' }, { filename: 'second.csv' },
    ]);
    let releaseFirst: (v: unknown) => void = () => {};
    (etlService.previewSource as ReturnType<typeof vi.fn>).mockImplementation((file: string) =>
      file === 'first.csv'
        ? new Promise(resolve => { releaseFirst = resolve; })
        : Promise.resolve({ table_name: 'second_table', columns: [{ name: 'b', type: 'INT' }], row_count: 2, preview: [] }),
    );

    renderPanel();
    fireEvent.click(screen.getByText('Visual Builder'));
    const select = await screen.findByDisplayValue('Select an uploaded file…');
    await screen.findByRole('option', { name: 'second.csv' });

    fireEvent.change(select, { target: { value: 'first.csv' } });
    fireEvent.change(select, { target: { value: 'second.csv' } });
    await screen.findByText('second_table');

    releaseFirst({ table_name: 'first_table', columns: [{ name: 'a', type: 'INT' }], row_count: 1, preview: [] });
    await new Promise(r => setTimeout(r, 20));

    expect(screen.queryByText('first_table')).not.toBeInTheDocument();
    expect(screen.getByText('second_table')).toBeInTheDocument();
  });
});

describe('PipelinesPanel Edit in Visual Builder (BUG-426)', () => {
  it('keeps the AI pipeline steps when its source file differs from the selected one', async () => {
    const { pipelineService } = await import('../../services/api');
    const { fireEvent } = await import('@testing-library/react');
    (uploadService.getUploadedFiles as ReturnType<typeof vi.fn>).mockResolvedValue([{ filename: 'products.csv' }]);
    (pipelineService.generate as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: 'success',
      pipeline: {
        name: 'Top products',
        source: { type: 'file', file_name: 'products.csv' },
        steps: [
          { id: 's1', type: 'filter', description: 'rating above 4', config: {} },
          { id: 's2', type: 'sort', description: 'by price', config: {} },
        ],
        sink: { format: 'csv' },
      },
    });

    renderPanel();
    fireEvent.change(await screen.findByPlaceholderText(/Read products\.csv/), { target: { value: 'top products' } });
    fireEvent.click(screen.getByText('Generate Pipeline'));
    fireEvent.click(await screen.findByText('Edit in Visual Builder'));

    expect(await screen.findByText('2 steps')).toBeInTheDocument();
  });
});

// ADR-002 phase 2b: a 'degraded' run wrote its sink but held rows aside or raised an
// alert. It was titled 'Pipeline Failed' (inviting a re-run that doubles an append
// sink), and an ETL run said 'Pipeline Complete' with no word of its quarantined rows.
describe('PipelinesPanel degraded runs (ADR-002 phase 2b)', () => {
  const heal = {
    sources: [], rows_quarantined: 3, repairs: 0, alerts: 1,
    quarantine_table: '_aura_quarantine_pipe_1',
  };

  beforeEach(() => {
    vi.clearAllMocks();
    monitor.result = null;
  });

  it('shows a degraded pipeline run as complete, with its quarantined rows', async () => {
    const { pipelineService } = await import('../../services/api');
    const { fireEvent } = await import('@testing-library/react');
    (pipelineService.generate as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: 'success',
      pipeline: { name: 'p', source: { type: 'file', file_name: 'a.csv' }, steps: [], sink: { format: 'csv' } },
    });
    (pipelineService.executeAsync as ReturnType<typeof vi.fn>).mockResolvedValue({ status: 'success', run_id: 'run_1' });
    monitor.result = {
      run_id: 'run_1', pipeline_id: 'pipe_1', status: 'degraded', rows_read: 10, rows_written: 7,
      columns_in: ['v'], columns_out: ['v'], steps_executed: 0, steps_skipped: 0, duration_ms: 5, heal,
    };

    renderPanel();
    fireEvent.change(await screen.findByPlaceholderText(/Read products\.csv/), { target: { value: 'x' } });
    fireEvent.click(screen.getByText('Generate Pipeline'));
    fireEvent.click(await screen.findByText('Execute Pipeline'));

    expect(await screen.findByText('Pipeline Complete — Needs Review')).toBeInTheDocument();
    expect(screen.queryByText('Pipeline Failed')).not.toBeInTheDocument();
    const notice = screen.getByTestId('heal-notice');
    expect(notice).toHaveTextContent('3 rows could not be verified');
    expect(notice).toHaveTextContent('_aura_quarantine_pipe_1');
    expect(notice).toHaveTextContent('1 data-quality alert');
    expect(screen.getByText('Degraded')).toHaveClass('text-warn');
  });

  it('still titles a failed pipeline run as failed', async () => {
    const { pipelineService } = await import('../../services/api');
    const { fireEvent } = await import('@testing-library/react');
    (pipelineService.generate as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: 'success',
      pipeline: { name: 'p', source: { type: 'file', file_name: 'a.csv' }, steps: [], sink: { format: 'csv' } },
    });
    (pipelineService.executeAsync as ReturnType<typeof vi.fn>).mockResolvedValue({ status: 'success', run_id: 'run_2' });
    monitor.result = {
      run_id: 'run_2', pipeline_id: 'pipe_1', status: 'failed', rows_read: 0, rows_written: 0,
      columns_in: [], columns_out: [], steps_executed: 0, steps_skipped: 0, duration_ms: 5, error: 'boom',
    };

    renderPanel();
    fireEvent.change(await screen.findByPlaceholderText(/Read products\.csv/), { target: { value: 'x' } });
    fireEvent.click(screen.getByText('Generate Pipeline'));
    fireEvent.click(await screen.findByText('Execute Pipeline'));

    expect(await screen.findByText('Pipeline Failed')).toBeInTheDocument();
    expect(screen.queryByTestId('heal-notice')).not.toBeInTheDocument();
  });

  it('tells the user a degraded ETL run held rows in quarantine', async () => {
    const { etlService } = await import('../../services/api');
    const { fireEvent } = await import('@testing-library/react');
    (uploadService.getUploadedFiles as ReturnType<typeof vi.fn>).mockResolvedValue([{ filename: 'a.csv' }]);
    (etlService.previewSource as ReturnType<typeof vi.fn>).mockResolvedValue({
      table_name: 'a', columns: [{ name: 'v', type: 'INT' }], row_count: 10, preview: [],
    });
    (etlService.execute as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: 'degraded', pipeline_name: 'p',
      source: { file: 'a.csv', row_count: 10, columns: [{ name: 'v', type: 'INT' }] },
      output: { row_count: 7, columns: [{ name: 'v', type: 'INT' }], file: 'a.parquet', format: 'parquet' },
      transform_sql: 'SELECT 1', transforms_applied: 0, preview: [], execution_time_ms: 5,
      preview_only: false, heal: { ...heal, alerts: 0 },
    });

    renderPanel();
    fireEvent.click(screen.getByText('Visual Builder'));
    const select = await screen.findByDisplayValue('Select an uploaded file…');
    await screen.findByRole('option', { name: 'a.csv' });
    fireEvent.change(select, { target: { value: 'a.csv' } });
    fireEvent.click(await screen.findByText('Execute Pipeline'));

    expect(await screen.findByText('Pipeline Complete — Needs Review')).toBeInTheDocument();
    const notice = screen.getByTestId('heal-notice');
    expect(notice).toHaveTextContent('3 rows could not be verified');
    expect(notice).toHaveTextContent('_aura_quarantine_pipe_1');
    expect(notice).not.toHaveTextContent('alert');
  });
});

// ADR-002 phase 2c: a repair no batch can prove is held and filed as a proposal. A person
// approves it once from the run's notice, and later runs apply it automatically. An approval
// lets UASR rewrite the column on every later batch and is ledger-logged, so (as for a
// recovery, BUG-143) the first click only arms it and a second, explicit click commits.
describe('PipelinesPanel repair proposals (ADR-002 phase 2c)', () => {
  const APPROVED = 'Approved for 90 days. Later runs apply it when their data still proves it.';
  const ALL_OF_THEM = 'A source\'s rows stay held until every repair proposed for it is approved.';
  const VOUCH = 'Approve only if whoever sends this data confirmed that the unit changed and the currency did not. The approval lasts 90 days, and AURA may not notice a change of currency in that time.';

  const proposal = (id: string, extra: Record<string, unknown> = {}) => ({
    type: 'rescale', column: 'amount', proof: { factor: 100 }, proposal_id: id,
    status: 'pending', times_seen: 3, ...extra,
  });
  const source = (name: string, proposedRepairs: unknown[]) => ({
    source: name, mode: 'healed', rows_in: 10, rows_out: 10, rows_quarantined: 0, alerts: [],
    proposed_repairs: proposedRepairs,
  });
  const healFor = (sources: unknown[], extra: Record<string, unknown> = {}) => ({
    sources, rows_quarantined: 0, repairs: 0, alerts: 0, proposals: 0, quarantine_table: null, ...extra,
  });
  // What ApiClient throws for a non-2xx answer: an Error carrying the HTTP status.
  const httpError = (status: number, message = 'raw upstream detail') =>
    Object.assign(new Error(message), { status });
  const approveMock = () => vi.mocked(pipelineService.approveRepairProposal);

  // The person's clicks: arm the approval, then confirm it (or cancel it).
  const arm = (id: string) => fireEvent.click(screen.getByTestId(`approve-proposal-${id}`));
  const confirm = (id: string) => fireEvent.click(screen.getByTestId(`confirm-approve-proposal-${id}`));
  const cancel = (id: string) => fireEvent.click(screen.getByTestId(`cancel-approve-proposal-${id}`));
  const approve = (id: string) => { arm(id); confirm(id); };

  // Runs a generated pipeline whose run summary carries ``heal``, leaving its result card up.
  async function showRunWithHeal(heal: Record<string, unknown>, status = 'degraded') {
    vi.mocked(pipelineService.generate).mockResolvedValue({
      status: 'success',
      pipeline: {
        name: 'p', source: { type: 'file', file_name: 'a.csv' }, steps: [], sink: { type: 'file', format: 'csv' },
      },
    });
    vi.mocked(pipelineService.executeAsync).mockResolvedValue({ status: 'success', run_id: 'run_1', topic: 't' });
    monitor.result = {
      run_id: 'run_1', pipeline_id: 'pipe_1', status, rows_read: 10, rows_written: 10,
      columns_in: ['amount'], columns_out: ['amount'], steps_executed: 0, steps_skipped: 0, duration_ms: 5, heal,
    };
    renderPanel();
    fireEvent.change(await screen.findByPlaceholderText(/Read products\.csv/), { target: { value: 'x' } });
    fireEvent.click(screen.getByText('Generate Pipeline'));
    fireEvent.click(await screen.findByText('Execute Pipeline'));
  }

  const onePending = () => healFor([source('orders', [proposal('ab12cd34')])], { proposals: 1 });

  beforeEach(() => {
    vi.clearAllMocks();
    monitor.result = null;
    vi.mocked(uploadService.getUploadedFiles).mockResolvedValue([]);
    approveMock().mockReset();
  });

  it('lists each pending proposal once, with a button that approves it by id', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    // No quarantined rows and no alerts: the proposals alone raise the notice. 'ab12cd34' is
    // reported by both sources and must be listed once.
    await showRunWithHeal(healFor([
      source('orders', [proposal('ab12cd34')]),
      source('refunds', [proposal('ab12cd34'), proposal('ef56ab78', { column: 'tax', proof: { factor: 1000 } })]),
    ], { proposals: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('Column amount changed units by a factor of 100: restoring it is proposed, not applied.');
    expect(notice).toHaveTextContent('Column tax changed units by a factor of 1000: restoring it is proposed, not applied.');
    expect(notice).not.toHaveTextContent('quarantine');
    expect(notice).not.toHaveTextContent('data-quality alert');
    expect(within(notice).getAllByRole('button')).toHaveLength(2);
    expect(screen.getByTestId('approve-proposal-ef56ab78')).toHaveAccessibleName('Approve the repair for column tax');

    fireEvent.click(screen.getByRole('button', { name: 'Approve the repair for column amount' }));
    confirm('ab12cd34');

    expect(approveMock()).toHaveBeenCalledExactlyOnceWith('ab12cd34', 90);
    expect(await within(notice).findByText(APPROVED)).toBeInTheDocument();
    // Approving one proposal leaves the other waiting, and the rows held.
    expect(screen.getByTestId('approve-proposal-ef56ab78')).toBeEnabled();
    expect(notice).toHaveTextContent(ALL_OF_THEM);
  });

  it('arms on the first click and sends nothing until Confirm approve', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');
    expect(notice).not.toHaveTextContent(ALL_OF_THEM); // there is only this one

    arm('ab12cd34');

    const group = within(notice).getByRole('group', { name: 'Confirm approval of the repair for column amount' });
    expect(group).toHaveTextContent(VOUCH);
    expect(within(group).getAllByRole('button').map(b => b.textContent)).toEqual(['Confirm approve', 'Cancel']);
    expect(screen.getByTestId('confirm-approve-proposal-ab12cd34')).toHaveFocus();
    // The Approve button is not shown a second time while the confirmation is up.
    expect(screen.queryByTestId('approve-proposal-ab12cd34')).not.toBeInTheDocument();
    expect(approveMock()).not.toHaveBeenCalled();

    confirm('ab12cd34');

    expect(approveMock()).toHaveBeenCalledExactlyOnceWith('ab12cd34', 90);
    expect(await within(notice).findByText(APPROVED)).toBeInTheDocument();
  });

  // BUG-728: an approval could be given here and ended only with an API call.
  it('ends an approval given here, in two clicks, and offers to approve again', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    vi.mocked(healingService.endApproval).mockResolvedValue({ status: 'revoked' });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');
    approve('ab12cd34');
    await within(notice).findByText(APPROVED);

    fireEvent.click(screen.getByRole('button', { name: 'End the approval of the repair for column amount' }));
    expect(healingService.endApproval).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('confirm-end-approval-ab12cd34'));

    expect(await within(notice).findByText('The approval has ended.')).toBeInTheDocument();
    expect(healingService.endApproval).toHaveBeenCalledExactlyOnceWith('ab12cd34');
    expect(within(notice).queryByText(APPROVED)).not.toBeInTheDocument();
    expect(screen.getByTestId('approve-proposal-ab12cd34')).toBeEnabled();
  });

  it.each([
    [409, 'This approval has already ended.'],
    [503, 'Could not end the approval. Try again.'],
  ])('keeps an approval it could not end (%i) and says why', async (status, why) => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    vi.mocked(healingService.endApproval).mockRejectedValue(httpError(status));
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');
    approve('ab12cd34');
    fireEvent.click(await within(notice).findByTestId('end-approval-ab12cd34'));
    fireEvent.click(screen.getByTestId('confirm-end-approval-ab12cd34'));

    expect(await within(notice).findByRole('alert')).toHaveTextContent(why);
    expect(within(notice).getByText(APPROVED)).toBeInTheDocument();
  });

  // BUG-728: a run whose data AURA had changed looked like any other run, and an alert was only a number.
  it('says what was repaired, on whose word, and lets the person end that approval', async () => {
    vi.mocked(healingService.endApproval).mockResolvedValue({ status: 'revoked' });
    const approval = { proposal_id: 'ab12cd34', decided_by: 'sam@acme.test', expires_at: '2027-03-24T12:00:00' };
    await showRunWithHeal(healFor([{ ...source('orders', []), repairs: [
      { type: 'rescale', column: 'amount', proof: { factor: 100, approval } },
      { type: 'rename', column: 'sku', proof: { from: 'article' } },
      { type: 'retype', column: 'qty', proof: { from: 'str', to: 'int' } },
      { type: 'new_column', column: 'region', proof: {} },
    ] }], { repairs: 4 }), 'success');

    const made = await screen.findByTestId('repairs-made');
    const until = new Date(Date.UTC(2027, 2, 24, 12)).toLocaleString([], { dateStyle: 'medium' });
    expect(made).toHaveTextContent(`Column 'amount' was divided by 100. sam@acme.test approved this until ${until}.`);
    expect(made).toHaveTextContent("Column 'article' got its name 'sku' back.");
    expect(made).toHaveTextContent("Column 'qty' was turned back into whole numbers.");
    expect(made).toHaveTextContent("Column 'region' is new and was kept.");
    expect(screen.queryByTestId('heal-notice')).not.toBeInTheDocument();

    expect(within(made).getAllByRole('button')).toHaveLength(1); // only the approved one can be ended
    fireEvent.click(screen.getByTestId('end-approval-ab12cd34'));
    fireEvent.click(screen.getByTestId('confirm-end-approval-ab12cd34'));
    expect(await within(made).findByText('The approval has ended.')).toBeInTheDocument();
    expect(within(made).queryByRole('button')).not.toBeInTheDocument();
  });

  it('says what each alert is about', async () => {
    const shift = "the repair of column 'amount' rests on the approval of sam@acme.test: revoke the approval if the feed is no longer in plain units of the same currency";
    await showRunWithHeal(healFor([
      { ...source('orders', []), alerts: [{ type: 'approval_mean_shift', details: shift }, { type: 'null_rate', details: 'Null rate rose in column(s): qty 0.0% -> 33.3%' }] },
      { ...source('refunds', []), alerts: [{ type: 'null_rate', details: 'Null rate rose in column(s): qty 0.0% -> 33.3%' }] },
    ], { alerts: 3 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('3 data-quality alerts raised on this load');
    expect(notice).toHaveTextContent(shift);
    expect(notice.textContent?.match(/Null rate rose/g)).toHaveLength(1);
  });

  it('sends nothing when the confirmation is cancelled, and restores the Approve button', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');

    arm('ab12cd34');
    cancel('ab12cd34');

    expect(within(notice).queryByRole('group')).not.toBeInTheDocument();
    expect(screen.queryByTestId('confirm-approve-proposal-ab12cd34')).not.toBeInTheDocument();
    expect(screen.getByTestId('approve-proposal-ab12cd34')).toBeEnabled();
    expect(approveMock()).not.toHaveBeenCalled();

    // Cancelling leaves the row working: it can be armed and confirmed afterwards.
    approve('ab12cd34');
    expect(approveMock()).toHaveBeenCalledExactlyOnceWith('ab12cd34', 90);
    expect(await within(notice).findByText(APPROVED)).toBeInTheDocument();
  });

  it('names each confirmation after its own column, and arming one leaves the others alone', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('ab12cd34'),
      proposal('ef56ab78', { column: 'tax', proof: { factor: 1000 } }),
    ])], { proposals: 2 }));
    const notice = await screen.findByTestId('heal-notice');

    arm('ef56ab78');

    expect(within(notice).getByRole('group', { name: 'Confirm approval of the repair for column tax' })).toBeInTheDocument();
    expect(within(notice).queryByRole('group', { name: 'Confirm approval of the repair for column amount' })).not.toBeInTheDocument();
    expect(screen.getByTestId('approve-proposal-ab12cd34')).toBeEnabled();

    arm('ab12cd34');

    expect(within(notice).getAllByRole('group').map(g => g.getAttribute('aria-label'))).toEqual([
      'Confirm approval of the repair for column amount',
      'Confirm approval of the repair for column tax',
    ]);
    expect(approveMock()).not.toHaveBeenCalled();
  });

  it('replaces the button with a confirmation once the approval is recorded', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');

    approve('ab12cd34');

    expect(await within(notice).findByText(APPROVED)).toBeInTheDocument();
    expect(screen.queryByTestId('approve-proposal-ab12cd34')).not.toBeInTheDocument();
    expect(screen.queryByTestId('confirm-approve-proposal-ab12cd34')).not.toBeInTheDocument();
    expect(within(notice).queryByRole('group')).not.toBeInTheDocument();
    expect(within(notice).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('disables the confirmation while the approval is in flight, so it cannot be sent twice', async () => {
    let settle: (answer: { status: string; proposal: Record<string, unknown> }) => void = () => {};
    approveMock().mockImplementation(() => new Promise(resolve => { settle = resolve; }));
    await showRunWithHeal(onePending());
    await screen.findByTestId('heal-notice');
    arm('ab12cd34');
    const button = screen.getByTestId('confirm-approve-proposal-ab12cd34');

    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect(button).toHaveTextContent('Approving…');
    expect(screen.getByTestId('cancel-approve-proposal-ab12cd34')).toBeDisabled();
    expect(screen.queryByTestId('approve-proposal-ab12cd34')).not.toBeInTheDocument();
    fireEvent.click(button);
    expect(approveMock()).toHaveBeenCalledTimes(1);

    settle({ status: 'approved', proposal: {} });
    expect(await screen.findByText(APPROVED)).toBeInTheDocument();
  });

  it.each([
    // Whoever decided first may have approved it, so this must not say that no approval is in force.
    [409, 'Somebody already decided on this repair, or its source got a new baseline'],
    [503, 'could not be confirmed yet. Run the pipeline again in a minute'],
    [500, 'Could not approve the repair'],
  ])('explains a %i, keeps the button, and does not claim an approval', async (status, wording) => {
    approveMock().mockRejectedValue(httpError(status));
    await showRunWithHeal(onePending());
    await screen.findByTestId('heal-notice');

    approve('ab12cd34');

    const alert = await within(screen.getByTestId('heal-notice')).findByRole('alert');
    expect(alert).toHaveTextContent(wording);
    // The server's own wording can carry internals; the notice says it in its own words.
    expect(alert).not.toHaveTextContent('raw upstream detail');
    // Back to the Approve button, disarmed: a retry is a fresh, deliberate two-click approval.
    expect(screen.getByTestId('approve-proposal-ab12cd34')).toBeEnabled();
    expect(screen.queryByTestId('confirm-approve-proposal-ab12cd34')).not.toBeInTheDocument();
    expect(screen.queryByText(APPROVED)).not.toBeInTheDocument();
  });

  it('does not claim an approval that a new baseline ended while it was made', async () => {
    approveMock().mockResolvedValue({ status: 'expired', proposal: { approval_ended: 'new_baseline' } });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');

    approve('ab12cd34');

    expect(await within(notice).findByRole('alert')).toHaveTextContent('not in force: the source got a new baseline');
    expect(within(notice).queryByText(APPROVED)).not.toBeInTheDocument();
    expect(screen.getByTestId('approve-proposal-ab12cd34')).toBeEnabled();
  });

  it('gives the generic message when the failure carries no HTTP status', async () => {
    approveMock().mockRejectedValue(new Error('Network error - backend may be offline'));
    await showRunWithHeal(onePending());
    await screen.findByTestId('heal-notice');

    approve('ab12cd34');

    const alert = await within(screen.getByTestId('heal-notice')).findByRole('alert');
    expect(alert).toHaveTextContent('Could not approve the repair');
    expect(alert).not.toHaveTextContent('backend may be offline');
  });

  it('lets the person retry after a failure, and clears the error on success', async () => {
    approveMock()
      .mockRejectedValueOnce(httpError(503))
      .mockResolvedValueOnce({ status: 'approved', proposal: {} });
    await showRunWithHeal(onePending());
    const notice = await screen.findByTestId('heal-notice');

    approve('ab12cd34');
    await within(notice).findByRole('alert');
    arm('ab12cd34');
    // A new attempt clears the old error as soon as it starts.
    expect(within(notice).queryByRole('alert')).not.toBeInTheDocument();
    confirm('ab12cd34');

    expect(await within(notice).findByText(APPROVED)).toBeInTheDocument();
    expect(within(notice).queryByRole('alert')).not.toBeInTheDocument();
    expect(approveMock()).toHaveBeenCalledTimes(2);
  });

  it('adds nothing when the run proposed no repairs', async () => {
    await showRunWithHeal(healFor([source('orders', [])], { rows_quarantined: 3 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('3 rows could not be verified');
    expect(notice).not.toHaveTextContent('proposed');
    expect(within(notice).queryByRole('button')).not.toBeInTheDocument();
  });

  it('copes with a heal summary that predates proposals', async () => {
    await showRunWithHeal({
      sources: [{ source: 'orders', mode: 'healed', rows_in: 10, rows_out: 7, rows_quarantined: 3, alerts: [] }],
      rows_quarantined: 3, repairs: 0, alerts: 0,
    });

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('3 rows could not be verified');
    expect(within(notice).queryByRole('button')).not.toBeInTheDocument();
  });

  it('shows no notice when nothing was held, flagged or proposed', async () => {
    await showRunWithHeal(healFor([source('orders', [])]), 'success');

    expect(await screen.findByText('Pipeline Complete')).toBeInTheDocument();
    expect(screen.queryByTestId('heal-notice')).not.toBeInTheDocument();
  });

  it('lists only pending proposals: decided or lapsed ones get no button', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('aaaa1111'),
      proposal('bbbb2222', { status: 'approved', decided_by: 'sam', decided_at: '2026-12-01T10:00:00Z' }),
      proposal('cccc3333', { status: 'rejected' }),
      proposal('dddd4444', { status: 'revoked' }),
      proposal('eeee5555', { status: 'expired' }),
    ])], { proposals: 1 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(within(notice).getAllByRole('button')).toHaveLength(1);
    expect(screen.getByTestId('approve-proposal-aaaa1111')).toBeInTheDocument();
    for (const id of ['bbbb2222', 'cccc3333', 'dddd4444', 'eeee5555']) {
      expect(screen.queryByTestId(`approve-proposal-${id}`)).not.toBeInTheDocument();
    }
    expect(notice.textContent?.match(/proposed, not applied/g)).toHaveLength(1);
  });

  it('offers no button when every proposal is already decided', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('bbbb2222', { status: 'approved' }),
      proposal('cccc3333', { status: 'rejected' }),
    ])], { rows_quarantined: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('2 rows could not be verified');
    expect(notice).not.toHaveTextContent('proposed');
    expect(within(notice).queryByRole('button')).not.toBeInTheDocument();
  });

  // BUG-728: such a load was held without a word about the decision that holds it.
  it('says whose decision keeps rows held, once per repair', async () => {
    const ended = proposal('dddd4444', { status: 'revoked', decided_by: 'sam@acme.test' });
    await showRunWithHeal(healFor([
      source('orders', [ended, proposal('cccc3333', { column: 'tax', status: 'rejected', decided_by: 'kim@acme.test' })]),
      source('refunds', [ended]),
    ], { rows_quarantined: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('sam@acme.test ended the approval of the repair for column amount, so rows that need it stay held. It can still be approved in the Healing Queue.');
    expect(notice).toHaveTextContent('kim@acme.test rejected the repair for column tax, so rows that need it stay held.');
    expect(notice.textContent?.match(/ended the approval/g)).toHaveLength(1);
  });

  it.each([
    ['lapsed', 'An earlier approval lapsed.'],
    ['new_baseline', 'An earlier approval was for a baseline that has since been replaced.'],
  ])('offers a repair whose approval ended again, and says why it ended (%s)', async (approval_ended, why) => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    await showRunWithHeal(healFor([source('orders', [
      // An approval that waits for the audit ledger has an expiry too, but has not ended.
      proposal('aaaa1111', { decided_by: 'sam', expires_at: '2026-09-01T10:00:00', approval_ended: null }),
      proposal('eeee5555', { column: 'tax', decided_by: 'sam', expires_at: '2026-09-01T10:00:00', approval_ended }),
    ])], { proposals: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice.textContent?.match(/An earlier approval/g)).toHaveLength(1);
    expect(notice).toHaveTextContent(`Column tax changed units by a factor of 100: restoring it is proposed, not applied. ${why}`);

    approve('eeee5555');
    await waitFor(() => expect(notice).toHaveTextContent(APPROVED));
    expect(approveMock()).toHaveBeenCalledExactlyOnceWith('eeee5555', 90);
  });

  it('passes on what UASR says to check before approving', async () => {
    const warning = "The last batch's mean is 4.1 standard errors from the baseline's, as after a currency conversion: check the currency before you approve this.";
    await showRunWithHeal(healFor([source('orders', [proposal('aaaa1111', { warning })])], { proposals: 1 }));

    expect(await screen.findByTestId('heal-notice')).toHaveTextContent(warning);
  });

  it('words a repair of another type, or without a factor, without inventing detail', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('aaaa1111', { proof: {} }),
      proposal('bbbb2222', { type: 'trim', column: 'sku', proof: undefined }),
    ])], { proposals: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('Column amount changed units: restoring it is proposed, not applied.');
    expect(notice).toHaveTextContent('A trim repair for column sku is proposed, not applied.');
    expect(notice).not.toHaveTextContent('factor');
  });

  it('words what the person vouches for to fit the repair', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('aaaa1111'),
      proposal('bbbb2222', { type: 'trim', column: 'sku', proof: undefined }),
    ])], { proposals: 2 }));
    const notice = await screen.findByTestId('heal-notice');

    arm('aaaa1111');
    arm('bbbb2222');

    expect(within(notice).getByRole('group', { name: 'Confirm approval of the repair for column amount' })).toHaveTextContent(VOUCH);
    const other = within(notice).getByRole('group', { name: 'Confirm approval of the repair for column sku' });
    expect(other).toHaveTextContent('Confirm that this repair is right for this feed. The approval lasts 90 days.');
    expect(other).not.toHaveTextContent('unit');
  });

  it('still says so when a pending proposal has no id to approve it by', async () => {
    await showRunWithHeal(healFor([source('orders', [
      proposal('aaaa1111'),
      { type: 'rescale', column: 'tax', proof: { factor: 10 }, status: 'pending' },
    ])], { proposals: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(within(notice).getAllByRole('button')).toHaveLength(1);
    expect(notice).toHaveTextContent('1 repair is proposed, not applied, and needs a person\'s decision.');
    expect(notice).toHaveTextContent(ALL_OF_THEM);
  });

  it('never leaves the notice empty when proposals are counted but none can be listed', async () => {
    await showRunWithHeal(healFor([source('orders', [])], { proposals: 2 }));

    const notice = await screen.findByTestId('heal-notice');
    expect(notice).toHaveTextContent('2 repairs are proposed, not applied, and need a person\'s decision.');
    expect(within(notice).queryByRole('button')).not.toBeInTheDocument();
  });

  it('also lists proposals from a visual-builder run', async () => {
    approveMock().mockResolvedValue({ status: 'approved', proposal: {} });
    (uploadService.getUploadedFiles as ReturnType<typeof vi.fn>).mockResolvedValue([{ filename: 'a.csv' }]);
    (etlService.previewSource as ReturnType<typeof vi.fn>).mockResolvedValue({
      table_name: 'a', columns: [{ name: 'amount', type: 'INT' }], row_count: 10, preview: [],
    });
    (etlService.execute as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: 'success', pipeline_name: 'p',
      source: { file: 'a.csv', row_count: 10, columns: [{ name: 'amount', type: 'INT' }] },
      output: { row_count: 10, columns: [{ name: 'amount', type: 'INT' }], file: 'a.parquet', format: 'parquet' },
      transform_sql: 'SELECT 1', transforms_applied: 0, preview: [], execution_time_ms: 5,
      preview_only: false, heal: onePending(),
    });

    renderPanel();
    fireEvent.click(screen.getByText('Visual Builder'));
    const select = await screen.findByDisplayValue('Select an uploaded file…');
    await screen.findByRole('option', { name: 'a.csv' });
    fireEvent.change(select, { target: { value: 'a.csv' } });
    fireEvent.click(await screen.findByText('Execute Pipeline'));
    await screen.findByTestId('approve-proposal-ab12cd34');

    approve('ab12cd34');

    expect(approveMock()).toHaveBeenCalledExactlyOnceWith('ab12cd34', 90);
    expect(await screen.findByText(APPROVED)).toBeInTheDocument();
  });
});
