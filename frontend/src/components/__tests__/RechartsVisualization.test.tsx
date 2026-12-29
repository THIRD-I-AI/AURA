import { render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import RechartsVisualization, { type ChartSpec } from '../RechartsVisualization';

const draw = (data: Record<string, unknown>[], chartSpec: ChartSpec) =>
  render(<RechartsVisualization data={data} chartSpec={chartSpec} />).container;
const lines = (container: HTMLElement) => container.querySelectorAll('.recharts-area-curve').length;
const names = () => screen.queryAllByRole('rowheader').map((header) => header.textContent);

describe('RechartsVisualization: the chart above an answer', () => {
  beforeEach(() => { vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 640, 192)); });

  const regions = [{ region: 'EU', revenue: 10, orders: 3 }, { region: 'US', revenue: 20, orders: 4 }];

  it('draws the proposed columns under the proposed title', () => {
    draw(regions, { type: 'bar', x: 'region', y: 'revenue', title: 'Sales by region' });
    expect(screen.getByRole('heading', { name: 'Sales by region' })).toBeInTheDocument();
    expect(names()).toEqual(['EU', 'US']);
    expect(screen.queryByRole('columnheader', { name: 'orders' })).not.toBeInTheDocument();
  });

  it('draws a proposed pie as bars, which can be compared', () => {
    draw(regions, { type: 'pie', x: 'region', y: ['revenue'] });
    expect(names()).toEqual(['EU', 'US']);
  });

  it('writes a single value as a figure', () => {
    draw([{ total_revenue: 12345 }], { type: 'kpi', y: ['total_revenue'], title: 'Total Revenue' });
    expect(screen.getByText('12,345')).toBeInTheDocument();
  });

  it('draws a line per name where the proposed columns repeat a month', () => {
    const rows = ['2026-01', '2026-02', '2026-03'].flatMap((month) => [{ month, channel: 'web', n: 1 }, { month, channel: 'store', n: 2 }]);
    expect(lines(draw(rows, { type: 'line', x: 'month', y: ['n'] }))).toBe(2);
  });

  it('counts how often each size occurs for a proposed histogram', () => {
    draw([1, 2, 2, 3, 3, 3, 4, 4, 5, 1].map((stars) => ({ stars })), { type: 'histogram', x: 'stars', y: null });
    expect(names()).toEqual(['1', '2', '3', '4', '5']);
  });

  it('reads numbers that arrive as text, but leaves names that look like numbers', () => {
    draw([{ store: '007', revenue: '10.5' }, { store: '008', revenue: '20' }], { type: 'bar', x: 'store', y: ['revenue'] });
    expect(names()).toEqual(['007', '008']);
    expect(screen.getByText('10.5')).toBeInTheDocument();
  });

  it('draws nothing, not a wrong chart, where no form fits or the columns are unknown', () => {
    expect(draw([{ label: 'a' }, { label: 'b' }], { type: 'bar' })).toBeEmptyDOMElement();
    expect(draw([], { type: 'bar', x: 'region', y: ['revenue'] })).toBeEmptyDOMElement();
    expect(names()).toEqual([]);
    draw(regions, { type: 'bubble', x: 'nope', y: ['gone'] });
    expect(names()).toEqual(['EU', 'US']);
  });
});
