/* What a query result can be drawn as, worked out from its column names and values.
   A form that would misread the data is not offered: no line through repeated dates,
   no two units on one axis, no bars for a list of raw rows. */

export type ChartForm = 'kpi' | 'line' | 'bar' | 'scatter' | 'table';

export interface Measure { name: string; values: (number | null)[] }
/** `tick` is empty where the axis has no label: between the round hours. */
export interface Moment { at: number; text: string; tick: string }

export interface Figures { form: 'kpi'; items: { name: string; value: number | null }[] }
/** Each inner list shares one axis. */
export interface Lines { form: 'line'; times: Moment[]; plots: Measure[][] }
export interface Bars { form: 'bar'; of: string; names: string[]; measures: Measure[] }
export interface Points { form: 'scatter'; x: string; y: string; points: { x: number; y: number; name?: string }[] }
export type Chart = Figures | Lines | Bars | Points;

export interface Charts { best: ChartForm; kpi?: Figures; line?: Lines; bar?: Bars; scatter?: Points }

/** One per colour of the chart palette (tokens.css); a colour is never used twice. */
export const MAX_SERIES = 6;
const MAX_FIGURES = 4;
const MAX_PLOTS = 4;
const MAX_BAR_MEASURES = 3;
/** Longer lists read better as a table. */
export const BARS_SHOWN = 12;
/** Fewer numbers than this are read faster than their distribution. */
const FEW = 10;
/** Beyond this, the smaller line lies flat on the axis of the larger one. */
const SAME_SCALE = 10;

// ── names ─────────────────────────────────────────────────────────────

export function wordsOf(name: string): string[] {
  return name.replace(/([\p{Ll}\p{N}])(\p{Lu})/gu, '$1 $2').toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean);
}

const PERIODS = ['year', 'quarter', 'month', 'week', 'day', 'hour'];
const NUMBERED = ['number', 'num', 'no', 'nr'];
const CODES = new Set(['id', 'code', 'key', 'zip', 'zipcode', 'postcode', 'sku', 'phone', 'account', ...NUMBERED]);

/** 'count(order_id)', 'orders_per_day' and 'sales_by_month' measure something, whatever their last word is. */
const measures = (words: string[]) => ['count', 'sum', 'avg'].includes(words[0]) || words.includes('per') || words.includes('by');

/** 'order_year' and 'week_number' count periods, 'days' and 'year_total' do not. A column without a name is
    called after its expression: '"month"(order_date)', "main.date_part('year', order_date)". */
function periodOf(name: string): string | undefined {
  const words = wordsOf(name);
  if (measures(words)) return undefined;
  const called = /^(?:(?:main\.)?date_part\('|")(\w+)/.exec(name)?.[1];
  const last = called ?? words.filter((word) => !NUMBERED.includes(word)).at(-1);
  return PERIODS.find((period) => period === last);
}

/** Codes name something, so they are not drawn as a size. 'num' on its own is somebody's count. */
function isCode(name: string): boolean {
  const words = wordsOf(name);
  return !measures(words) && CODES.has(words.at(-1) ?? '') && (words.length > 1 || !NUMBERED.includes(words[0]));
}

const UNITS = new Map([
  ['money', 'revenue sales amount cost costs price prices profit spend income fee fees tax budget turnover'],
  ['count', 'count orders customers users items units quantity qty visits sessions'],
  ['share', 'rate share pct percent percentage ratio margin conversion'],
  ...['temperature', 'humidity', 'pressure', 'speed', 'weight', 'duration', 'age', 'score', 'rating', 'distance']
    .map((word) => [word, word] as const),
].flatMap(([unit, words]) => words.split(' ').map((word) => [word, unit] as const)));

const unitOf = (name: string) => wordsOf(name).map((word) => UNITS.get(word)).find(Boolean);

// ── time ──────────────────────────────────────────────────────────────

const ISO = /^(\d{4})-(\d\d)(?:-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?)?$/;
const PERIOD = /^(\d{4})-?([QW])(\d\d?)$/i;

const format = (options: Intl.DateTimeFormatOptions) => {
  const formatter = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', ...options });
  return (at: number) => formatter.format(at);
};
const MONTH = format({ month: 'short' });
const MONTH_YEAR = format({ month: 'short', year: 'numeric' });
const DAY = format({ month: 'short', day: 'numeric' });
const DAY_YEAR = format({ month: 'short', day: 'numeric', year: 'numeric' });
const CLOCK = format({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const yearOf = (at: number) => new Date(at).getUTCFullYear();
const HOUR = 3_600_000;
const DAY_LONG = 24 * HOUR;

/** The clock is taken as it is written; a chart in the reader's own zone would show another hour than the table. */
function isoTime(value: string): { at: number; hasDay: boolean } | null {
  const match = ISO.exec(value);
  if (!match) return null;
  const [year, month, day, hour, minute, second] = match.slice(1).map((part) => (part === undefined ? undefined : Number(part)));
  const at = Date.UTC(year!, month! - 1, day ?? 1, hour ?? 0, minute ?? 0, second ?? 0);
  const real = year! >= 1900 && year! <= 2200 && new Date(at).getUTCMonth() === month! - 1;
  return real ? { at, hasDay: day !== undefined } : null;
}

function isoMoments(values: string[]): Moment[] | null {
  const times = values.map(isoTime);
  if (!times.every((time) => time !== null)) return null;
  const at = times.map((time) => time.at);
  const oneYear = new Set(at.map(yearOf)).size === 1;
  const span = Math.max(...at) - Math.min(...at);
  const day = span > 300 * DAY_LONG ? MONTH_YEAR : DAY;
  if (at.some((time) => time % DAY_LONG !== 0)) {
    const step = [1, 3, 6, 12].map((hours) => hours * HOUR).find((one) => span <= 8 * one) ?? DAY_LONG;
    const round = at.filter((time) => time % step === 0).length > 1;
    const tick = (time: number) => (step === DAY_LONG || time % DAY_LONG === 0 ? day(time) : CLOCK(time));
    return at.map((time) => ({ at: time, text: `${DAY_YEAR(time)}, ${CLOCK(time)}`, tick: round && time % step !== 0 ? '' : tick(time) }));
  }
  // date_trunc('month', …) answers with the first day of each month.
  const months = times.every((time) => !time.hasDay)
    || (new Set(at).size > 1 && at.every((time) => new Date(time).getUTCDate() === 1));
  if (months) return at.map((time) => ({ at: time, text: MONTH_YEAR(time), tick: oneYear ? MONTH(time) : MONTH_YEAR(time) }));
  return at.map((time) => ({ at: time, text: DAY_YEAR(time), tick: day(time) }));
}

function namedPeriods(values: string[]): Moment[] | null {
  const matches = values.map((value) => PERIOD.exec(value));
  if (!matches.every((match) => match !== null)) return null;
  if (new Set(matches.map((match) => match[2].toUpperCase())).size > 1) return null;
  const oneYear = new Set(matches.map((match) => match[1])).size === 1;
  return matches.map(([, year, letter, number]) => {
    const short = `${letter.toUpperCase()}${Number(number)}`;
    const daysPer = letter.toUpperCase() === 'Q' ? 91 : 7;
    return { at: Date.UTC(Number(year), 0, 1 + (Number(number) - 1) * daysPer), text: `${short} ${year}`, tick: oneYear ? short : `${short} ${year}` };
  });
}

function countedPeriods(period: string, values: number[]): Moment[] {
  const within = (low: number, high: number) => values.every((value) => value >= low && value <= high);
  const text = (value: number) => {
    if (period === 'month' && within(1, 12)) return MONTH(Date.UTC(2000, value - 1));
    if (period === 'quarter' && within(1, 4)) return `Q${value}`;
    if (period === 'hour' && within(0, 23)) return `${String(value).padStart(2, '0')}:00`;
    return String(value);
  };
  return values.map((value) => ({ at: value, text: text(value), tick: text(value) }));
}

// ── columns ───────────────────────────────────────────────────────────

interface Column {
  name: string;
  kind: 'number' | 'time' | 'label' | 'empty' | 'other';
  values: unknown[];
  /** Per row; null where the time is missing. Only for kind 'time'. */
  moments: (Moment | null)[];
}

function readColumn(name: string, values: unknown[]): Column {
  const known = values.filter((value) => value !== null && value !== undefined);
  const column = (kind: Column['kind'], times: Moment[] = []): Column => {
    let next = 0;
    const moments = times.length ? values.map((value) => (value === null || value === undefined ? null : times[next++])) : [];
    return { name, kind, values, moments };
  };
  if (!known.length) return column('empty');
  if (known.some((value) => typeof value === 'object')) return column('other');
  if (known.every((value): value is number => typeof value === 'number')) {
    if (!known.every(Number.isInteger)) return column('number');
    const period = periodOf(name);
    if (period) return column('time', countedPeriods(period, known));
    return column(isCode(name) ? 'label' : 'number');
  }
  if (known.every((value): value is string => typeof value === 'string')) {
    const years = periodOf(name) === 'year' && known.every((value) => /^\d{4}$/.test(value));
    const times = years ? countedPeriods('year', known.map(Number)) : isoMoments(known) ?? namedPeriods(known);
    if (times) return column('time', times);
  }
  return column('label');
}

/** Numbers that name something (ids, years) stay as they are; the rest line up on the right. */
export function measureColumns(columns: string[], rows: unknown[][]): boolean[] {
  return columns.map((name, i) => readColumn(name, rows.map((row) => row[i])).kind === 'number');
}

const measure = (column: Column, order: number[]): Measure =>
  ({ name: column.name, values: order.map((row) => (column.values[row] as number | null | undefined) ?? null) });

// ── forms ─────────────────────────────────────────────────────────────

function figuresOf(columns: Column[], rowCount: number): Figures | undefined {
  if (rowCount !== 1 || columns.length > MAX_FIGURES) return undefined;
  if (!columns.every(({ kind }) => kind === 'number' || kind === 'empty')) return undefined;
  return { form: 'kpi', items: columns.map(({ name, values }) => ({ name, value: (values[0] as number | null | undefined) ?? null })) };
}

const largest = (series: Measure) => Math.max(...series.values.map((value) => Math.abs(value ?? 0)));

/** Series share an axis when their names do not speak of different units and their sizes are comparable. */
function plotsOf(series: Measure[]): Measure[][] | undefined {
  const sizes = series.map(largest).filter((size) => size > 0);
  const comparable = !sizes.length || Math.max(...sizes) <= SAME_SCALE * Math.min(...sizes);
  if (new Set(series.map(({ name }) => unitOf(name))).size === 1 && comparable) return [series];
  return series.length <= MAX_PLOTS ? series.map((one) => [one]) : undefined;
}

function linesOf(columns: Column[], rowCount: number): Lines | undefined {
  const times = columns.filter(({ kind }) => kind === 'time');
  const numbers = columns.filter(({ kind }) => kind === 'number');
  const labels = columns.filter(({ kind }) => kind === 'label');
  if (times.length !== 1 || !numbers.length || times.length + numbers.length + labels.length !== columns.length) return undefined;
  const moments = times[0].moments;
  if (!moments.every((moment) => moment !== null)) return undefined;
  const order = Array.from({ length: rowCount }, (_, row) => row).sort((a, b) => moments[a].at - moments[b].at);

  if (!labels.length) {
    if (new Set(moments.map(({ at }) => at)).size !== rowCount || rowCount < 2 || numbers.length > MAX_SERIES) return undefined;
    const plots = plotsOf(numbers.map((column) => measure(column, order)));
    return plots && { form: 'line', times: order.map((row) => moments[row]), plots };
  }

  // One row per time and name ('month, channel, revenue'): a line per name, in the names' own
  // order, so that a line keeps its colour when next month's result is sorted differently.
  if (labels.length !== 1 || numbers.length !== 1) return undefined;
  const nameOf = (row: number) => textOf(labels[0].values[row]);
  const names = [...new Set(order.map(nameOf))].sort((a, b) => a.localeCompare(b));
  const steps = [...new Map(order.map((row) => [moments[row].at, moments[row]])).values()];
  if (names.length > MAX_SERIES || steps.length < 2) return undefined;
  const cells = new Map(order.map((row) => [JSON.stringify([moments[row].at, nameOf(row)]), numbers[0].values[row] as number | null]));
  if (cells.size !== rowCount) return undefined;
  const series = names.map((name) => ({ name, values: steps.map(({ at }) => cells.get(JSON.stringify([at, name])) ?? null) }));
  return { form: 'line', times: steps, plots: [series] };
}

function barsOf(columns: Column[], rowCount: number): Bars | undefined {
  const numbers = columns.filter(({ kind }) => kind === 'number');
  const names = columns.filter(({ kind }) => kind === 'label' || kind === 'time');
  if (!numbers.length || numbers.length > MAX_BAR_MEASURES || numbers.length + names.length !== columns.length) return undefined;
  if (names.length < 1 || names.length > 2) return undefined;
  const rows = Array.from({ length: rowCount }, (_, row) => row);
  const texts = rows.map((row) => names.map((column) => (column.kind === 'time' ? column.moments[row]?.text ?? '—' : textOf(column.values[row]))).join(' · '));
  if (new Set(texts).size !== rowCount) return undefined;
  return { form: 'bar', of: names.map(({ name }) => name).join(' · '), names: texts, measures: numbers.map((column) => measure(column, rows)) };
}

/** How often each size occurs, for a result that is one long column of numbers. */
function histogramOf(columns: Column[], rowCount: number): Bars | undefined {
  if (columns.length !== 1 || columns[0].kind !== 'number' || rowCount < FEW) return undefined;
  const values = columns[0].values.filter((value): value is number => typeof value === 'number');
  const whole = values.every(Number.isInteger);
  const high = Math.max(...values);
  const edges = roundSteps(Math.min(...values), whole ? high + 1 : high, BARS_SHOWN - 2, whole);
  const step = edges[1] - edges[0];
  const counts = edges.slice(1).map(() => 0);
  for (const value of values) counts[Math.min(counts.length - 1, Math.floor((value - edges[0]) / step))] += 1;
  const name = (from: number, i: number) => {
    if (whole) return step === 1 ? String(from) : `${fullNumber(from)} – ${fullNumber(edges[i + 1] - 1)}`;
    return `${fullNumber(from)} – ${fullNumber(edges[i + 1])}`;
  };
  return { form: 'bar', of: columns[0].name, names: edges.slice(0, -1).map(name), measures: [{ name: 'rows', values: counts }] };
}

function pointsOf(columns: Column[], rowCount: number): Points | undefined {
  const numbers = columns.filter(({ kind }) => kind === 'number');
  const labels = columns.filter(({ kind }) => kind === 'label');
  if (numbers.length !== 2 || labels.length > 1 || numbers.length + labels.length !== columns.length || rowCount < 3) return undefined;
  const [x, y] = numbers;
  const points = x.values.flatMap((at, row) => {
    const to = y.values[row];
    return typeof at === 'number' && typeof to === 'number' ? [{ x: at, y: to, name: labels[0] && textOf(labels[0].values[row]) }] : [];
  });
  return points.length ? { form: 'scatter', x: x.name, y: y.name, points } : undefined;
}

export function chartsFor(columnNames: string[], rows: unknown[][]): Charts {
  const columns = columnNames.map((name, i) => readColumn(name, rows.map((row) => row[i])));
  const kpi = figuresOf(columns, rows.length);
  const line = linesOf(columns, rows.length);
  const list = barsOf(columns, rows.length);
  const histogram = histogramOf(columns, rows.length);
  const scatter = pointsOf(columns, rows.length);
  const listed = columns.filter(({ kind }) => kind === 'label' || kind === 'time').length;
  let best: ChartForm = 'table';
  if (kpi) best = 'kpi';
  else if (line && line.times.length > 2) best = 'line';
  else if (histogram || (list && listed === 1 && rows.length > 1 && rows.length <= BARS_SHOWN)) best = 'bar';
  else if (scatter && !listed && rows.length >= FEW) best = 'scatter';
  return { best, kpi, line, bar: list ?? histogram, scatter };
}

export const fits = (charts: Charts, form: string): form is ChartForm =>
  form === 'table' || (['kpi', 'line', 'bar', 'scatter'] as const).some((one) => one === form && charts[one] !== undefined);

/** The form a tile was saved with, or the best one: also when its query has changed and the saved form no longer fits. */
export const formFor = (charts: Charts, saved: string): ChartForm => (fits(charts, saved) ? saved : charts.best);

// ── axis ──────────────────────────────────────────────────────────────

/** Steps of 1, 2, 2.5 or 5 (times ten): recharts would write 650, 1,300, 1,950. */
function roundSteps(low: number, high: number, steps: number, whole: boolean): number[] {
  const rough = (high - low) / steps || Math.abs(high) || 1;
  const power = 10 ** Math.floor(Math.log10(rough));
  let step = [1, 2, 2.5, 5, 10].map((times) => times * power).find((one) => one >= rough) ?? 10 * power;
  if (whole) step = Math.max(1, Math.round(step));
  const first = Math.floor(low / step);
  const last = Math.max(first + 1, Math.ceil(high / step));
  return Array.from({ length: last - first + 1 }, (_, i) => Number(((first + i) * step).toPrecision(15)));
}

/** From zero, unless every value lies so far from it that their movement could not be seen. */
export function ticksFor(values: number[], steps: number): number[] {
  const [low, high] = [Math.min(...values), Math.max(...values)];
  return roundSteps(low >= 0 && low <= high * 0.7 ? 0 : low, high <= 0 && high >= low * 0.7 ? 0 : high, steps, values.every(Number.isInteger));
}

// ── texts ─────────────────────────────────────────────────────────────

/** BUG-493: String() turns a STRUCT into '[object Object]' and a LIST into '1,2,3'. */
export function textOf(value: unknown): string {
  if (value === null || value === undefined) return '—';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

type NumberText = (value: number | null) => string;

const numbers = (options: Intl.NumberFormatOptions): NumberText => {
  const formatter = new Intl.NumberFormat('en-US', options);
  return (value) => (value === null ? '—' : formatter.format(value));
};
export const fullNumber = numbers({ maximumFractionDigits: 20 });
const sizeOf = (values: (number | null)[]) => Math.max(0, ...values.map((value) => Math.abs(value ?? 0)));
const decimalsOf = (values: (number | null)[]) =>
  Math.max(0, ...values.map((value) => fullNumber(value).split('.')[1]?.length ?? 0));

/** Numbers that are read together get the same number of decimals, so that their digits line up. */
export function numbersToRead(values: (number | null)[]): NumberText {
  const size = sizeOf(values);
  if (size >= 1e7) return numbers({ notation: 'compact', maximumSignificantDigits: 4 });
  if (size >= 1e4) return numbers({ maximumFractionDigits: 0 });
  if (size > 0 && size < 1) return numbers({ maximumSignificantDigits: 3 });
  const digits = Math.min(2, decimalsOf(values));
  return numbers({ minimumFractionDigits: digits, maximumFractionDigits: digits });
}

const six = numbers({ maximumFractionDigits: 6 });
const tiny = numbers({ notation: 'scientific', maximumSignificantDigits: 3 });
/** One number on its own, without the noise that ends a sum of floats (0.30000000000000004). */
export const plainNumber: NumberText = (value) => (value && Math.abs(value) < 1e-6 ? tiny : six)(value);

/** The same for a column of numbers, which share their number of decimals. */
export function numbersToLookUp(values: (number | null)[]): NumberText {
  const digits = Math.min(6, decimalsOf(values));
  const even = numbers({ minimumFractionDigits: digits, maximumFractionDigits: digits });
  return (value) => (value && Math.abs(value) < 10 ** -digits ? tiny : even)(value);
}

/** Exact, because the steps are round: rounding would write 1.23M beside each of them. */
export const numbersOnAxis = (values: (number | null)[]): NumberText =>
  numbers({ notation: sizeOf(values) >= 1e4 ? 'compact' : 'standard', maximumSignificantDigits: 15 });
