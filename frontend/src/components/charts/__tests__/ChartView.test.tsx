import { render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { ChartView } from '../ChartView';
import { chartsFor, type Charts } from '../chartData';

function draw(form: Exclude<keyof Charts, 'best'>, columns: string[], rows: unknown[][], rest: { title?: string; truncated?: boolean } = {}) {
  return render(<ChartView chart={chartsFor(columns, rows)[form]!} {...rest} />).container;
}

describe('ChartView (BUG-734)', () => {
  // jsdom has no layout, and a chart without a size draws nothing.
  beforeEach(() => { vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 320, 192)); });

  it('writes a figure with its name, which only screen readers get where the title says it', () => {
    draw('kpi', ['average_order'], [[272.731]], { title: 'Average order' });
    expect(screen.getByText('average_order')).toHaveClass('sr-only');
    expect(screen.getByText('272.73')).toHaveAttribute('title', '272.731');
  });

  it('draws bars from the zero line, and says every value in the row', () => {
    const container = draw('bar', ['region', 'profit'], [['North', 75], ['South', -25], ['West', null]]);
    const bars = [...container.querySelectorAll('rect')].map((bar) => [bar.getAttribute('x'), bar.getAttribute('width')]);
    expect(bars).toEqual([['25%', '75%'], ['0%', '25%']]);
    const row = screen.getByRole('rowheader', { name: 'South' }).closest('tr')!;
    expect(within(row).getByText('-25')).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'profit' })).toBeInTheDocument();
  });

  it('says how many bars it leaves out', () => {
    const rows = Array.from({ length: 40 }, (_, i) => [`Customer ${i}`, i]);
    draw('bar', ['customer', 'amount'], rows, { truncated: true });
    expect(screen.getAllByRole('rowheader')).toHaveLength(12);
    expect(screen.getByText('Showing the first 12 of more than 40.')).toBeInTheDocument();
  });

  it('draws a line per measure with its latest value, and no legend mark for a single one', () => {
    const rows = [['2026-01', 5, 3], ['2026-02', 8, 4], ['2026-03', 9, 6.5]];
    const container = draw('line', ['month', 'web', 'store'], rows);
    expect(screen.getByRole('figure', { name: 'Line chart of web, store, Jan 2026 to Mar 2026' })).toBeInTheDocument();
    expect(container.querySelectorAll('.recharts-area-curve')).toHaveLength(2);
    expect(screen.getAllByRole('listitem').map((item) => item.textContent)).toEqual(['web9.0', 'store6.5']);
    expect(container.querySelectorAll('li .bg-chart-1, li .bg-chart-2')).toHaveLength(2);

    const single = draw('line', ['month', 'web'], rows.map(([month, web]) => [month, web]));
    expect(single.querySelectorAll('li [aria-hidden]')).toHaveLength(0);
  });

  it('marks a value that has no neighbours, which a line cannot show', () => {
    const container = draw('line', ['month', 'n'], [['2026-01', 5], ['2026-02', null], ['2026-03', 9], ['2026-04', 7]]);
    expect(container.querySelectorAll('circle')).toHaveLength(2); // January, and the end of the line
  });

  it('draws points for two measures', () => {
    const container = draw('scatter', ['price', 'quantity'], [[1.5, 9], [2.5, 7], [3.5, 4]]);
    expect(screen.getByRole('figure', { name: 'Scatter plot of quantity against price, 3 points' })).toBeInTheDocument();
    expect(container.querySelectorAll('.recharts-scatter-symbol')).toHaveLength(3);
  });
});
