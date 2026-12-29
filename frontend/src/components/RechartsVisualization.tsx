/* The chart above an answer in the chat. The backend's VisualizationAgent proposes a type and its
   columns; the drawing, and what a result may be drawn as, is the dashboards'. */
import { ChartView } from '@/components/charts/ChartView';
import { chartsFor, type Chart, type ChartForm } from '@/components/charts/chartData';

export interface ChartSpec {
  type: string;
  x?: string | null;
  y?: string[] | string | null;
  title?: string;
}

const FORMS: Record<string, Exclude<ChartForm, 'table'>> = {
  kpi: 'kpi', line: 'line', multi_line: 'line', area: 'line', scatter: 'scatter',
  bar: 'bar', stacked_bar: 'bar', pie: 'bar', histogram: 'bar',
};

/** The agent also counts a text column of numbers as numeric. */
const numberIn = (value: unknown) => (typeof value === 'string' && value.trim() && Number.isFinite(Number(value)) ? Number(value) : value);

/** The proposed form, on the proposed columns or on all of them; else the form that fits the result. */
function chartOf(data: Record<string, unknown>[], { type, x, y }: ChartSpec): Chart | undefined {
  const all = Object.keys(data[0]);
  const measures = [y ?? []].flat();
  const proposed = [...new Set([x, ...measures])].filter((name) => typeof name === 'string' && all.includes(name)) as string[];
  const [own, whole] = [proposed, all].map((names) =>
    chartsFor(names, data.map((row) => names.map((name) => (measures.includes(name) ? numberIn(row[name]) : row[name])))));
  const form = FORMS[type];
  return own[form] ?? whole[form] ?? (whole.best === 'table' ? undefined : whole[whole.best]);
}

/** Draws nothing where no form fits: the answer's own table is right below. */
export default function RechartsVisualization({ data, chartSpec }: { data: Record<string, unknown>[]; chartSpec: ChartSpec }) {
  const chart = data.length ? chartOf(data, chartSpec) : undefined;
  if (!chart) return null;
  return (
    <div className="flex w-2xl max-w-full min-w-0 flex-col gap-2 border border-border bg-card p-3">
      {chartSpec.title && <h3 className="truncate text-xs font-semibold text-card-foreground" title={chartSpec.title}>{chartSpec.title}</h3>}
      <ChartView chart={chart} title={chartSpec.title} />
    </div>
  );
}
