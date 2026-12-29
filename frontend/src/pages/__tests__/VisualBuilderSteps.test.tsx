import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../services/api', () => ({
  API_BASE_URL: '',
  APPROVAL_DAYS: 90,
  healingService: {},
  etlService: { previewSource: vi.fn(), execute: vi.fn() },
  uploadService: { getUploadedFiles: vi.fn() },
  pipelineService: { list: vi.fn(), generate: vi.fn(), save: vi.fn() },
}));

import PipelinesPanel from '../PipelinesPanel';
import { etlService, pipelineService, uploadService } from '../../services/api';
import type { ETLTransformStep, PipelineDef } from '../../services/api';
import { ToastProvider } from '../../contexts/ToastContext';
import run from './visualBuilderSteps.json';

const user = userEvent.setup();

beforeEach(() => {
  vi.mocked(uploadService.getUploadedFiles).mockResolvedValue([{ filename: 'sales.csv' }] as never);
  vi.mocked(pipelineService.list).mockResolvedValue({ status: 'success', pipelines: [] } as never);
  vi.mocked(etlService.previewSource).mockResolvedValue({ table_name: 'sales', row_count: 6, columns: run.columns, preview: [] } as never);
  vi.mocked(etlService.execute).mockReset().mockResolvedValue({ status: 'error', error: 'not run here' } as never);
});

async function openBuilder() {
  render(<ToastProvider><PipelinesPanel /></ToastProvider>);
  await user.click(screen.getByText('Visual Builder'));
  await screen.findByRole('option', { name: 'sales.csv' });
  await user.selectOptions(screen.getByDisplayValue('Select an uploaded file…'), 'sales.csv');
  await screen.findByText('table:', { exact: false });
}

/** Has the AI make a pipeline for the file that is chosen in its tab. */
async function askTheAi(steps: Partial<ETLTransformStep>[], source: PipelineDef['source'] = { type: 'file', file_name: 'sales.csv' }) {
  vi.mocked(pipelineService.generate).mockResolvedValue({
    status: 'success',
    pipeline: { name: 'p', source, steps: steps.map((s, i) => ({ id: `ai_${i}`, description: '', config: {}, ...s })), sink: { type: 'file', format: 'csv' } },
  } as never);
  render(<ToastProvider><PipelinesPanel /></ToastProvider>);
  await screen.findByRole('option', { name: 'sales.csv' });
  await user.selectOptions(screen.getAllByRole('combobox')[0], 'sales.csv');
  await user.type(screen.getAllByRole('textbox')[0], 'do it');
  await user.click(screen.getByRole('button', { name: /generate/i }));
}

/** The card of a step, by its place. */
const card = (n: number) => within(screen.getByRole('group', { name: new RegExp(`^Step ${n}:`) }));

async function add(step: string) {
  const n = screen.queryAllByRole('group', { name: /^Step \d+:/ }).length + 1;
  await user.click(screen.getByText('+ Add Transform Step'));
  await user.click(screen.getByRole('button', { name: new RegExp(`${step}$`) }));
  return card(n);
}

const literally = (text: string) => text.replace(/[{[]/g, '$&$&'); // user-event reads single ones as keys

/** What the run was asked to do, without the ids. */
async function sent() {
  await user.click(screen.getByRole('button', { name: 'Execute Pipeline' }));
  await waitFor(() => expect(etlService.execute).toHaveBeenCalled());
  return vi.mocked(etlService.execute).mock.lastCall![0].transforms.map(({ id, ...step }) => {
    expect(id).toBeTruthy();
    return step;
  });
}

describe('Visual Builder steps (BUG-714, BUG-715)', () => {
  it('sends what was chosen and typed, one step of each kind, under the names the engine reads', async () => {
    await openBuilder();

    let step = await add('Deduplicate');
    await user.click(step.getByRole('button', { name: 'id' }));

    step = await add('Fill Missing');
    await user.selectOptions(step.getByLabelText('Column'), 'price');
    await user.type(step.getByLabelText('Value'), '0');

    step = await add('Filter Rows');
    await user.type(step.getByLabelText('Description of step 3'), 'no refunds');
    await user.selectOptions(step.getByLabelText('Keep rows where'), 'price');
    await user.selectOptions(step.getByLabelText('Comparison'), 'is at least');
    await user.type(step.getByLabelText('Value'), '0');

    step = await add('Rename Columns');
    await user.selectOptions(step.getByLabelText('Column'), 'Shop Name');
    await user.type(step.getByLabelText('New name'), 'shop, or stall');

    step = await add('Add Column');
    await user.type(step.getByLabelText('Column name'), 'total');
    await user.type(step.getByLabelText('Expression (SQL)'), 'price * quantity');

    step = await add('Cast Type');
    await user.selectOptions(step.getByLabelText('Column'), 'total');
    await user.selectOptions(step.getByLabelText('New type'), 'DOUBLE');

    step = await add('Drop Columns');
    await user.click(step.getByRole('button', { name: 'note' }));
    await user.click(step.getByRole('button', { name: 'id' }));

    step = await add('Aggregate');
    await user.click(step.getByRole('button', { name: 'shop, or stall' }));
    await user.selectOptions(step.getByLabelText('Of'), 'total');
    await user.type(step.getByLabelText('Name of the result'), 'turnover (net)');
    await user.click(step.getByRole('button', { name: '+ Add a calculation' }));
    await user.selectOptions(step.getAllByLabelText('Calculate')[1], 'Count');

    step = await add('Sort');
    await user.selectOptions(step.getByLabelText('Column'), 'turnover (net)');
    await user.selectOptions(step.getByLabelText('Order'), 'Descending');

    step = await add('Keep First Rows');
    await user.clear(step.getByLabelText('Number of rows to keep'));
    await user.type(step.getByLabelText('Number of rows to keep'), '1');

    step = await add('Custom SQL');
    await user.type(step.getByRole('textbox', { name: /^Custom SQL/ }), literally('SELECT *, "turnover (net)" / "COUNT__" AS mean FROM {{prev}}'));

    expect(await sent()).toEqual(run.steps);
  }, 60_000);

  it('takes a list of columns as it is typed, where only a run can tell the columns', async () => {
    await openBuilder();
    await add('Custom SQL');
    const step = await add('Aggregate');
    const groups = step.getByLabelText('One row for each, separated by commas');
    await user.type(groups, 'shop, city');
    expect(groups).toHaveValue('shop, city');
    await user.type(step.getByLabelText('Of'), 'price');
    expect((await sent())[1].config).toEqual({
      group_by: ['shop', 'city'], aggregations: [{ function: 'SUM', column: 'price', alias: '' }],
    });
  }, 30_000);

  it('keeps a row that is not complete yet, and offers each column once', async () => {
    await openBuilder();
    const step = await add('Rename Columns');
    await user.type(step.getByLabelText('New name'), 'cost');
    expect(step.getByLabelText('New name')).toHaveValue('cost');
    await user.selectOptions(step.getByLabelText('Column'), 'price');
    await user.click(step.getByRole('button', { name: '+ Rename another column' }));
    const [first, second] = step.getAllByLabelText('Column');
    expect(within(first).getByRole('option', { name: 'price' })).toBeInTheDocument();
    expect(within(second).queryByRole('option', { name: 'price' })).toBeNull();
    await user.selectOptions(second, 'note');
    await user.type(step.getAllByLabelText('New name')[1], 'remark');
    await user.click(step.getByRole('button', { name: 'Remove the new name cost' }));
    expect((await sent())[0].config).toEqual({ mapping: { note: 'remark' } });
  }, 30_000);

  it('filters by a condition in SQL as well', async () => {
    await openBuilder();
    const step = await add('Filter Rows');
    await user.click(step.getByRole('button', { name: 'Write it in SQL instead' }));
    await user.type(step.getByRole('textbox', { name: /SQL condition/ }), 'price > 10 OR note IS NULL');
    expect((await sent())[0].config).toEqual({ condition: 'price > 10 OR note IS NULL' });
    await user.click(step.getByRole('button', { name: 'Choose a column instead' }));
    expect(step.getByLabelText('Keep rows where')).toHaveValue('');
  }, 30_000);

  it("shows an AI pipeline's steps as the AI wrote them, and runs them unchanged", async () => {
    const steps = [
      { type: 'filter', description: 'keep both', config: { column: 'Shop Name', operator: 'in', value: ['north', 'south'] } },
      { type: 'rename_columns', description: '', config: { mapping: { 'Shop Name': 'shop' } } },
      { type: 'aggregate', description: '', config: { group_by: ['SHOP'], aggregations: [{ function: 'stddev', column: 'price', alias: 'spread' }] } },
      { type: 'sort', description: '', config: { column: 'price', direction: 'desc' } },
      {
        type: 'join', description: '', config: { join_type: 'LEFT', left_key: 'shop', right_key: 'area' },
        join_source: { type: 'file', file_name: 'managers.csv' },
      },
    ] as Partial<ETLTransformStep>[];
    await askTheAi(steps);
    await user.click(await screen.findByText('Edit in Visual Builder'));
    await screen.findByText('table:', { exact: false });

    expect(card(1).getByLabelText('Comparison')).toHaveDisplayValue('is one of');
    expect(card(1).getByLabelText('Values, separated by commas')).toHaveValue('north, south');
    expect(card(2).getByLabelText('Column')).toHaveValue('Shop Name');
    expect(card(2).getByLabelText('New name')).toHaveValue('shop');
    expect(card(3).getByRole('button', { name: 'shop' })).toHaveAttribute('aria-pressed', 'true');
    expect(card(3).getByLabelText('Calculate')).toHaveDisplayValue('STDDEV');
    // The aggregate leaves "shop" and "spread": the AI sorted by a column that is gone.
    expect(card(4).getByLabelText('Column')).toHaveDisplayValue('price (not a column here)');
    expect(card(4).getByLabelText('Order')).toHaveDisplayValue('Descending');
    expect(card(5).getByText('with: managers.csv')).toBeInTheDocument();

    expect(await sent()).toEqual(steps.map(s => ({ join_source: undefined, ...s })));
  }, 30_000);

  it('does not offer the builder, which starts from a file, for a pipeline that reads a database', async () => {
    await askTheAi([{ type: 'limit', config: { count: 5 } }], { type: 'postgresql', table: 'orders' });
    expect(await screen.findByText('Save Pipeline')).toBeInTheDocument();
    expect(screen.queryByText('Edit in Visual Builder')).toBeNull();
  });
});
