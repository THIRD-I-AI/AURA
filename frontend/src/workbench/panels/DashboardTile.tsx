/* One tile of an open dashboard: the saved query's result as figures, lines, bars or a table. */
import { ChartBar, ChartLine, ChartScatter, Hash, Table2, type LucideIcon } from 'lucide-react';

import { ChartView } from '@/components/charts/ChartView';
import { fits, formFor, fullNumber, measureColumns, numbersToLookUp, textOf, type ChartForm, type Charts } from '@/components/charts/chartData';
import { Button } from '@/components/ui-kit/button';
import { cn } from '@/lib/cn';
import type { RenderedTile } from '../../services/api';

// The gateway already caps what it returns.
const TABLE_ROWS_SHOWN = 100;

const FORMS: { form: ChartForm; as: string; Icon: LucideIcon }[] = [
  { form: 'kpi', as: 'figures', Icon: Hash },
  { form: 'line', as: 'lines', Icon: ChartLine },
  { form: 'bar', as: 'bars', Icon: ChartBar },
  { form: 'scatter', as: 'points', Icon: ChartScatter },
  { form: 'table', as: 'a table', Icon: Table2 },
];

function ResultTable({ tile, name }: { tile: RenderedTile; name: string }) {
  const rows = tile.rows.slice(0, TABLE_ROWS_SHOWN);
  const measures = measureColumns(tile.columns, tile.rows)
    .map((isMeasure, i) => (isMeasure ? numbersToLookUp(rows.map((row) => row[i] as number | null)) : null));
  return (
    <div role="group" aria-label={`Rows of ${name}`} tabIndex={0} className="max-h-60 overflow-auto outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50">
      <table className="w-full border-collapse font-mono text-2xs">
        <thead className="sticky top-0">
          <tr>
            {tile.columns.map((column, i) => (
              <th key={i} scope="col" className={cn('border-b border-border px-2 py-1 font-semibold text-text-secondary', measures[i] ? 'text-right' : 'text-left')}>{column}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {row.map((value, j) => {
                const text = measures[j] ? measures[j](value as number | null) : textOf(value);
                const title = measures[j] ? fullNumber(value as number | null) : text;
                return (
                  <td key={j} title={title} className={cn('max-w-48 truncate border-b border-border-hairline px-2 py-1 text-card-foreground', measures[j] && 'text-right tabular-nums')}>{text}</td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What the tile leaves out, if anything. */
function leftOut({ rows, truncated }: RenderedTile, form: ChartForm): string | null {
  if (form === 'table' && rows.length > TABLE_ROWS_SHOWN) return `Showing the first ${TABLE_ROWS_SHOWN} of ${truncated ? 'more than ' : ''}${rows.length} rows.`;
  return truncated ? `${form === 'table' ? 'Showing' : 'Drawn from'} the first ${rows.length} rows of a longer result.` : null;
}

export function DashboardTile({ tile, charts, onShowAs }: { tile: RenderedTile; charts: Charts; onShowAs: (form: ChartForm) => void }) {
  const name = tile.title || tile.saved_query_id;
  const drawable = tile.status === 'success' && tile.rows.length > 0;
  const form = formFor(charts, tile.chart_type);
  const chart = form === 'table' ? undefined : charts[form];
  const offered = FORMS.filter((option) => fits(charts, option.form));
  const note = drawable ? leftOut(tile, form) : null;
  return (
    <div className="group flex min-w-0 flex-col gap-2 border border-border bg-card p-3" data-testid={`dashboard-render-tile-${tile.tile_id}`}>
      <div className="flex items-center gap-2">
        <h4 className="min-w-0 flex-1 truncate text-xs font-semibold text-card-foreground" title={name}>{name}</h4>
        {offered.length > 1 && (
          <div role="group" aria-label={`Show ${name} as`} className="-my-1 flex shrink-0 opacity-0 group-focus-within:opacity-100 group-hover:opacity-100 pointer-coarse:opacity-100">
            {offered.map(({ form: option, as, Icon }) => (
              <Button key={option} variant="ghost" size="icon-xs" aria-pressed={option === form} aria-label={`Show as ${as}`} title={`Show as ${as}`}
                className={cn('text-text-tertiary', option === form && 'bg-selected text-text-primary')} onClick={() => onShowAs(option)}>
                <Icon />
              </Button>
            ))}
          </div>
        )}
      </div>
      {tile.status === 'missing' && <div className="font-mono text-2xs text-warn">The saved query behind this tile no longer exists.</div>}
      {tile.status === 'error' && <div className="font-mono text-2xs text-danger">{tile.error || 'This tile failed to run.'}</div>}
      {tile.status === 'success' && tile.rows.length === 0 && <div className="font-mono text-2xs text-text-tertiary">No rows.</div>}
      {chart && <ChartView chart={chart} title={tile.title} truncated={tile.truncated} />}
      {drawable && !chart && <ResultTable tile={tile} name={name} />}
      {note && <div className="font-mono text-2xs text-text-tertiary">{note}</div>}
    </div>
  );
}
