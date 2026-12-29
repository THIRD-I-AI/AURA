import { describe, expect, it } from 'vitest';

import { chartsFor, formFor, measureColumns, numbersOnAxis, numbersToLookUp, numbersToRead, plainNumber, ticksFor } from '../chartData';

const forms = (columns: string[], rows: unknown[][]) => {
  const { best, ...offered } = chartsFor(columns, rows);
  return { best, offered: Object.entries(offered).filter(([, chart]) => chart).map(([form]) => form) };
};
const months = (n: number) => Array.from({ length: n }, (_, i) => `2026-${String(i + 1).padStart(2, '0')}`);

describe('what a result is drawn as (BUG-734)', () => {
  it.each<[string, string[], unknown[][], string]>([
    ['one number', ['revenue'], [[465547.18]], 'kpi'],
    ['a few numbers, one of them unknown', ['orders', 'forecast'], [[1707, null]], 'kpi'],
    ['a number per month', ['month', 'revenue'], months(12).map((m, i) => [m, 100 + i]), 'line'],
    ['a number per year, as numbers', ['fiscal_year', 'revenue'], [2023, 2024, 2025, 2026].map((y) => [y, y * 2]), 'line'],
    ['two years', ['year', 'revenue'], [[2025, 10], [2026, 12]], 'bar'],
    ['a number per region', ['region', 'revenue'], [['North', 5], ['South', 3]], 'bar'],
    ['orders per hour of the day', ['hour', 'orders'], [8, 9, 10, 11].map((h) => [h, h * 3]), 'line'],
    ['one long column of numbers', ['amount'], Array.from({ length: 50 }, (_, i) => [i * 1.5]), 'bar'],
    ['pairs of numbers', ['price', 'quantity'], Array.from({ length: 30 }, (_, i) => [i + 0.5, 30 - i]), 'scatter'],
    ['raw rows', ['order_id', 'day', 'region', 'channel', 'amount'], [[1, '2026-01-01', 'North', 'web', 5], [2, '2026-01-01', 'South', 'web', 7]], 'table'],
    ['a long list of names', ['customer', 'amount'], Array.from({ length: 40 }, (_, i) => [`Customer ${i}`, i]), 'table'],
    ['a count of ids', ['region', 'count(order_id)'], [['North', 5], ['South', 3]], 'bar'],
    ['a count called num', ['region', 'num'], [['North', 5], ['South', 3]], 'bar'],
    ['a rate per day', ['region', 'orders_per_day'], [['North', 5], ['South', 3]], 'bar'],
    ["DuckDB's name for a month", ['"month"(order_date)', 'sum(amount)'], months(12).map((_, i) => [i + 1, 100 + i]), 'line'],
    ["DuckDB's name for a year", ["main.date_part('year', order_date)", 'count_star()'], [[2024, 5], [2025, 7], [2026, 6]], 'line'],
    ['ids and codes', ['order_id', 'zip'], [[1, 12345], [2, 23456], [3, 34567]], 'table'],
    ['nested values', ['tags', 'n'], [[['a'], 1], [['b'], 2]], 'table'],
  ])('%s', (_, columns, rows, best) => {
    expect(forms(columns, rows).best).toBe(best);
  });

  it('puts the months in order, whatever the order of the rows', () => {
    const { line } = chartsFor(['month', 'revenue'], [['2026-03-01T00:00:00', 3], ['2026-01-01T00:00:00', 1], ['2026-02-01T00:00:00', null]]);
    expect(line?.times.map(({ text }) => text)).toEqual(['Jan 2026', 'Feb 2026', 'Mar 2026']);
    expect(line?.plots).toEqual([[{ name: 'revenue', values: [1, null, 3] }]]);
  });

  it('draws a line per name, in the order of the names, with a gap where a month has no row', () => {
    const rows = [['2026-02', 'web', 8], ['2026-01', 'web', 5], ['2026-01', 'store', 3], ['2026-03', 'store', 4], ['2026-03', 'web', 9]];
    expect(chartsFor(['month', 'channel', 'revenue'], rows).line?.plots).toEqual([[
      { name: 'store', values: [3, null, 4] }, { name: 'web', values: [5, 8, 9] },
    ]]);
  });

  it('never puts two units, or a small number beside a large one, on one axis', () => {
    const plots = (...names: string[]) => chartsFor(['month', ...names], months(4).map((m, i) => [m, 1000 + i, 1200 - i]))
      .line?.plots.map((plot) => plot.map(({ name }) => name));
    expect(plots('web', 'store')).toEqual([['web', 'store']]);
    expect(plots('revenue', 'cost')).toEqual([['revenue', 'cost']]);
    expect(plots('revenue', 'orders')).toEqual([['revenue'], ['orders']]);
    const sizes = chartsFor(['month', 'web', 'store'], months(4).map((m, i) => [m, 90_000 + i, 12 + i]));
    expect(sizes.line?.plots).toHaveLength(2);
  });

  it('offers no line where one would mislead', () => {
    const repeated = [['2026-01', 1], ['2026-01', 2], ['2026-02', 3]];
    expect(forms(['month', 'revenue'], repeated)).toEqual({ best: 'table', offered: [] });
    expect(forms(['month', 'revenue'], [['2026-01', 1], [null, 2], ['2026-03', 3]]).offered).not.toContain('line');
    expect(forms(['day', 'revenue'], [['2026-02-30', 1], ['2026-02-28', 2], ['2026-02-27', 3]]).offered).not.toContain('line');
    const seven = months(2).flatMap((m) => 'abcdefg'.split('').map((name, i) => [m, name, i]));
    expect(forms(['month', 'name', 'n'], seven).offered).not.toContain('line');
  });

  it('names the bars after everything that tells two rows apart', () => {
    const { bar } = chartsFor(['region', 'channel', 'n'], [['North', 'web', 1], ['North', 'store', -2], [null, 'web', null]]);
    expect(bar).toEqual({ form: 'bar', of: 'region · channel', names: ['North · web', 'North · store', '— · web'], measures: [{ name: 'n', values: [1, -2, null] }] });
    expect(forms(['region', 'n'], [['North', 1], ['North', 2]]).offered).not.toContain('bar');
  });

  it('counts how often each size occurs, every row once', () => {
    const { bar } = chartsFor(['stars'], [5, 5, 4, 5, 1, 2, 5, 4, 3, 5].map((stars) => [stars]));
    expect(bar?.names).toEqual(['1', '2', '3', '4', '5']);
    expect(bar?.measures).toEqual([{ name: 'rows', values: [1, 1, 1, 2, 5] }]);
    for (const values of [Array.from({ length: 200 }, (_, i) => 99.5 + i / 7), Array.from({ length: 200 }, (_, i) => i * i - 300), Array(12).fill(0), Array.from({ length: 30 }, (_, i) => 1_735_450_000_001 + (i % 5))]) {
      const counts = chartsFor(['x'], values.map((value) => [value])).bar!.measures[0].values as number[];
      expect(counts.reduce((sum, n) => sum + n, 0)).toBe(values.length);
      expect(counts.length).toBeLessThanOrEqual(12);
    }
  });

  it('keeps the saved form as long as it fits', () => {
    const charts = chartsFor(['region', 'revenue'], [['North', 5], ['South', 3]]);
    expect(['auto', 'table', 'bar', 'line', 'pie', 'best'].map((saved) => formFor(charts, saved))).toEqual(['bar', 'table', 'bar', 'bar', 'bar', 'bar']);
  });
});

describe('texts', () => {
  const ticks = (values: string[]) => chartsFor(['at', 'n'], values.map((at, i) => [at, i])).line!.times.map(({ tick }) => tick);

  it('labels the axis with what differs', () => {
    expect(ticks(['2026-01-05', '2026-01-06', '2026-01-07'])).toEqual(['Jan 5', 'Jan 6', 'Jan 7']);
    expect(ticks(['2025-12-30', '2025-12-31', '2026-01-01'])).toEqual(['Dec 30', 'Dec 31', 'Jan 1']);
    expect(ticks(['2025-11', '2025-12', '2026-01'])).toEqual(['Nov 2025', 'Dec 2025', 'Jan 2026']);
    expect(ticks(['2026-Q1', '2026-Q2', '2026-Q3'])).toEqual(['Q1', 'Q2', 'Q3']);
    expect(ticks(['2026-01-05T23:30:00', '2026-01-06T00:00:00', '2026-01-06T00:30:00', '2026-01-06T01:00:00'])).toEqual(['', 'Jan 6', '', '01:00']);
    expect(ticks(['2026-01-05T09:17:00', '2026-01-05T10:18:00', '2026-01-05T11:19:00'])).toEqual(['09:17', '10:18', '11:19']);
  });

  it('shows the time as it is written, in any time zone', () => {
    const { line } = chartsFor(['at', 'n'], [['2026-06-01T09:00:00+02:00', 1], ['2026-06-01T10:00:00+02:00', 2], ['2026-06-01T11:00:00+02:00', 3]]);
    expect(line?.times[0].text).toBe('Jun 1, 2026, 09:00');
  });

  it('gives numbers that are read together the same decimals', () => {
    expect([25854.49, 112213.79].map(numbersToRead([25854.49, 112213.79]))).toEqual(['25,854', '112,214']);
    expect([272.5, 81.25, null].map(numbersToRead([272.5, 81.25, null]))).toEqual(['272.50', '81.25', '—']);
    expect(numbersToRead([0.0374])(0.0374)).toBe('0.0374');
    expect(numbersToRead([1234567890])(1234567890)).toBe('1.235B');
    expect([106354.6, 85179.85].map(numbersToLookUp([106354.6, 85179.85]))).toEqual(['106,354.60', '85,179.85']);
    expect([0.1 + 0.2, 0, 1.234e-9].map(numbersToLookUp([0.1 + 0.2, 0, 1.234e-9]))).toEqual(['0.300000', '0.000000', '1.23E-9']);
    expect([0.1 + 0.2, 1.234e-9, 272.7312829525483, null].map(plainNumber)).toEqual(['0.3', '1.23E-9', '272.731283', '—']);
  });

  it('divides an axis into round steps, from zero unless that hides the movement', () => {
    expect(ticksFor([100, 2530], 4)).toEqual([0, 1000, 2000, 3000]);
    expect(ticksFor([240, 330], 2)).toEqual([200, 250, 300, 350]);
    expect(ticksFor([-7200, 10800], 4)).toEqual([-10000, -5000, 0, 5000, 10000, 15000]);
    expect(ticksFor([0, 0], 4)).toEqual([0, 1]);
    expect(ticksFor([1, 2, 3], 4)).toEqual([0, 1, 2, 3]);
    expect(ticksFor([1_735_450_000_001, 1_735_450_000_003], 2)).toEqual([1_735_450_000_001, 1_735_450_000_002, 1_735_450_000_003]);
    expect([0, 0.05, 0.1].map(numbersOnAxis([0, 0.05, 0.1]))).toEqual(['0', '0.05', '0.1']);
    expect([0, 12500].map(numbersOnAxis([0, 12500]))).toEqual(['0', '12.5K']);
    expect([1_234_500, 1_234_600].map(numbersOnAxis([1_234_500, 1_234_600]))).toEqual(['1.2345M', '1.2346M']);
  });

  it('lines up measures on the right, not ids and years', () => {
    expect(measureColumns(['order_id', 'year', 'region', 'amount'], [[1, 2026, 'North', 2], [2, 2026, 'South', 3.5]])).toEqual([false, false, false, true]);
  });
});
