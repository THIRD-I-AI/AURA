/* The forms a result is drawn in: figures, bars, lines and points. Dashboard tiles and the
   chat share them. Colours come from the chart palette in tokens.css, always in its order. */
import { Fragment, useId } from 'react';
import { Area, AreaChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Scatter, ScatterChart, Tooltip, XAxis, YAxis } from 'recharts';

import { cn } from '@/lib/cn';
import {
  BARS_SHOWN, fullNumber, numbersOnAxis, numbersToRead, plainNumber, ticksFor, wordsOf,
  type Bars, type Chart, type Figures, type Lines, type Measure, type Moment, type Points,
} from './chartData';

const SWATCHES = ['bg-chart-1', 'bg-chart-2', 'bg-chart-3', 'bg-chart-4', 'bg-chart-5', 'bg-chart-6'];
const AXIS_TEXT = { fill: 'var(--text-tertiary)', fontSize: 11 };

function FigureRow({ items, title }: { items: Figures['items']; title?: string | null }) {
  const saidByTitle = items.length === 1 && wordsOf(items[0].name).join(' ') === wordsOf(title ?? '').join(' ');
  return (
    <dl className="flex flex-wrap gap-x-8 gap-y-3">
      {items.map(({ name, value }, i) => (
        <div key={i} className="min-w-0">
          <dt className={cn('truncate font-mono text-2xs text-text-tertiary', saidByTitle && 'sr-only')} title={name}>{name}</dt>
          <dd className="font-display text-3xl leading-tight font-semibold text-text-primary" title={fullNumber(value)}>{numbersToRead([value])(value)}</dd>
        </div>
      ))}
    </dl>
  );
}

function BarRows({ of, names, measures, truncated }: Bars & { truncated?: boolean }) {
  const shown = names.slice(0, BARS_SHOWN);
  const columns = measures.map((measure) => {
    const values = measure.values.slice(0, BARS_SHOWN);
    const low = Math.min(0, ...values.map((value) => value ?? 0));
    const span = Math.max(0, ...values.map((value) => value ?? 0)) - low || 1;
    return { name: measure.name, values, text: numbersToRead(values), percent: (value: number) => `${(100 * value) / span}%`, low };
  });
  const head = 'truncate p-0 pb-1 font-mono text-2xs font-normal tracking-normal text-text-tertiary normal-case';
  return (
    <>
      <table className="w-full text-2xs">
        <thead>
          <tr className="border-0 bg-transparent">
            <th scope="col" className={cn(head, 'max-w-36')} title={of}>{of}</th>
            {columns.map(({ name }, i) => <th key={i} scope="col" colSpan={2} className={cn(head, 'max-w-24 text-right')} title={name}>{name}</th>)}
          </tr>
        </thead>
        <tbody>
          {shown.map((name, row) => (
            <tr key={name} className="border-0">
              <th scope="row" className="w-px max-w-36 truncate py-1 pr-1 text-left text-xs font-normal text-text-secondary" title={name}>{name}</th>
              {columns.map(({ values, text, percent, low }, i) => {
                const value = values[row];
                return (
                  <Fragment key={i}>
                    <td className="p-0 pl-2">
                      <svg aria-hidden className="block h-2.5 w-full min-w-8">
                        {low < 0 && <line x1={percent(-low)} x2={percent(-low)} y1="0" y2="100%" className="stroke-border-strong" />}
                        {value !== null && <rect x={percent(Math.min(0, value) - low)} width={percent(Math.abs(value))} height="100%" className="fill-chart-1" />}
                      </svg>
                    </td>
                    <td className="w-px p-0 pl-2 text-right font-mono font-normal whitespace-nowrap text-text-primary tabular-nums" title={fullNumber(value)}>{text(value)}</td>
                  </Fragment>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {names.length > BARS_SHOWN && (
        <div className="font-mono text-2xs text-text-tertiary">Showing the first {BARS_SHOWN} of {truncated ? 'more than ' : ''}{names.length}.</div>
      )}
    </>
  );
}

type Point = { at: number; row: number } & Record<`v${number}`, number | null>;
interface DotProps { cx?: number; cy?: number; index?: number; value?: unknown }

function Reading({ active, payload, times, series }: { active?: boolean; payload?: readonly { payload?: Point }[]; times: Moment[]; series: Measure[] }) {
  const row = payload?.[0]?.payload?.row;
  if (!active || row === undefined) return null;
  return (
    <div className="border border-border-strong bg-popover px-2.5 py-1.5 text-2xs text-popover-foreground">
      <div className="mb-1 text-text-tertiary">{times[row].text}</div>
      {series.map(({ name, values }, i) => (
        <div key={i} className="flex items-center gap-2">
          <span aria-hidden className={cn('h-0.5 w-3 shrink-0', SWATCHES[i])} />
          <span className="font-mono font-semibold">{plainNumber(values[row])}</span>
          <span className="text-text-secondary">{name}</span>
        </div>
      ))}
    </div>
  );
}

/** Fills the room its tile has: the chart lies over it, or it could never become smaller again. */
function LinePlot({ times, series, small, hideTimes, syncId }: { times: Moment[]; series: Measure[]; small: boolean; hideTimes: boolean; syncId?: string }) {
  const points = times.map(({ at }, row) => ({ at, row, ...Object.fromEntries(series.map(({ values }, i) => [`v${i}`, values[row]])) }) as Point);
  const ticks = new Map(times.filter(({ tick }) => tick).map(({ at, tick }) => [at, tick]));
  const levels = ticksFor(series.flatMap(({ values }) => values.filter((value) => value !== null)), small ? 2 : 4);
  const filled = series.length === 1 && levels[0] === 0;
  return (
    <div className={cn('relative flex-1', small ? 'min-h-24' : 'min-h-48')}>
      <ResponsiveContainer className="absolute inset-0" initialDimension={{ width: 320, height: small ? 96 : 192 }}>
        <AreaChart data={points} syncId={syncId} margin={{ top: 8, right: 8, bottom: hideTimes ? 8 : 0, left: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--border-hairline)" />
          <XAxis dataKey="at" type="number" domain={['dataMin', 'dataMax']} ticks={[...ticks.keys()]} tickFormatter={(at: number) => ticks.get(at) ?? ''}
            interval="equidistantPreserveStart" minTickGap={12} hide={hideTimes} height={20} tick={AXIS_TEXT} tickLine={false} axisLine={{ stroke: 'var(--border-strong)' }} />
          <YAxis width="auto" domain={[levels[0], levels[levels.length - 1]]} ticks={levels} interval={0} tickFormatter={numbersOnAxis(levels)} tick={AXIS_TEXT} tickLine={false} axisLine={false} />
          {levels.includes(0) && <ReferenceLine y={0} stroke="var(--border-strong)" />}
          <Tooltip isAnimationActive={false} cursor={{ stroke: 'var(--border-strong)' }} content={<Reading times={times} series={series} />} />
          {series.map(({ name, values }, i) => {
            const colour = `var(--chart-${i + 1})`;
            const last = values.map((value) => value !== null).lastIndexOf(true);
            return (
              <Area key={i} dataKey={`v${i}`} name={name} type="linear" stroke={colour} strokeWidth={2} fill={colour} fillOpacity={filled ? 0.12 : 0}
                isAnimationActive={false} activeDot={{ r: 4, fill: colour, stroke: 'var(--card-bg)', strokeWidth: 2 }}
                dot={({ cx, cy, index = 0 }: DotProps) => {
                  const alone = values[index] !== null && (values[index - 1] ?? null) === null && (values[index + 1] ?? null) === null;
                  if (cx === undefined || cy === undefined || (index !== last && !alone)) return <g key={index} />;
                  return <circle key={index} cx={cx} cy={cy} r={4} fill={colour} stroke="var(--card-bg)" strokeWidth={2} />;
                }} />
            );
          })}
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

function LinePlots({ times, plots }: Lines) {
  const id = useId();
  const latest = times.length - 1;
  const names = plots.flat().map(({ name }) => name).join(', ');
  const texts = plots.map((series) => numbersToRead(series.flatMap(({ values }) => values)));
  return (
    <figure className="flex flex-1 flex-col gap-2" aria-label={`Line chart of ${names}, ${times[0].text} to ${times[latest].text}`}>
      {plots.map((series, i) => (
        <div key={i} className="flex min-w-0 flex-1 flex-col gap-1">
          <div className="flex items-start justify-between gap-3 text-2xs">
            <ul className="flex min-w-0 flex-wrap gap-x-4 gap-y-0.5">
              {series.map(({ name, values }, s) => (
                <li key={s} className="flex min-w-0 items-center gap-1.5">
                  {series.length > 1 && <span aria-hidden className={cn('h-0.5 w-3 shrink-0', SWATCHES[s])} />}
                  <span className="truncate text-text-secondary" title={name}>{name}</span>
                  <span className="font-mono font-semibold text-text-primary" title={fullNumber(values[latest])}>{texts[i](values[latest])}</span>
                </li>
              ))}
            </ul>
            {i === 0 && <span className="shrink-0 text-text-tertiary">{times[latest].text}</span>}
          </div>
          <LinePlot times={times} series={series} small={plots.length > 1} hideTimes={i < plots.length - 1} syncId={plots.length > 1 ? id : undefined} />
        </div>
      ))}
    </figure>
  );
}

function PointReading({ active, payload, x, y }: { active?: boolean; payload?: readonly { payload?: Points['points'][number] }[]; x: string; y: string }) {
  const point = payload?.[0]?.payload;
  if (!active || !point) return null;
  return (
    <div className="border border-border-strong bg-popover px-2.5 py-1.5 text-2xs text-popover-foreground">
      {point.name !== undefined && <div className="mb-1 text-text-tertiary">{point.name}</div>}
      {([[x, point.x], [y, point.y]] as const).map(([name, value], i) => (
        <div key={i} className="flex items-center gap-2">
          <span className="font-mono font-semibold">{plainNumber(value)}</span>
          <span className="text-text-secondary">{name}</span>
        </div>
      ))}
    </div>
  );
}

function PointPlot({ x, y, points }: Points) {
  const [across, up] = [ticksFor(points.map((point) => point.x), 5), ticksFor(points.map((point) => point.y), 4)];
  return (
    <figure className="flex flex-1 flex-col gap-1" aria-label={`Scatter plot of ${y} against ${x}, ${points.length} points`}>
      <span className="truncate text-2xs text-text-secondary" title={y}>{y}</span>
      <div className="relative min-h-48 flex-1">
        <ResponsiveContainer className="absolute inset-0" initialDimension={{ width: 320, height: 192 }}>
          <ScatterChart margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="var(--border-hairline)" />
            <XAxis dataKey="x" type="number" domain={[across[0], across[across.length - 1]]} ticks={across} tickFormatter={numbersOnAxis(across)} height={20}
              tick={AXIS_TEXT} tickLine={false} axisLine={{ stroke: 'var(--border-strong)' }} />
            <YAxis dataKey="y" type="number" width="auto" domain={[up[0], up[up.length - 1]]} ticks={up} interval={0} tickFormatter={numbersOnAxis(up)}
              tick={AXIS_TEXT} tickLine={false} axisLine={false} />
            <Tooltip isAnimationActive={false} cursor={false} content={<PointReading x={x} y={y} />} />
            <Scatter data={points} isAnimationActive={false} fill="var(--chart-1)" fillOpacity={0.75} stroke="var(--card-bg)" />
          </ScatterChart>
        </ResponsiveContainer>
      </div>
      <span className="truncate text-right text-2xs text-text-secondary" title={x}>{x}</span>
    </figure>
  );
}

/** `truncated`: the query had more rows than the chart was given. */
export function ChartView({ chart, title, truncated }: { chart: Chart; title?: string | null; truncated?: boolean }) {
  if (chart.form === 'kpi') return <FigureRow items={chart.items} title={title} />;
  if (chart.form === 'bar') return <BarRows {...chart} truncated={truncated} />;
  if (chart.form === 'scatter') return <PointPlot {...chart} />;
  return <LinePlots {...chart} />;
}
