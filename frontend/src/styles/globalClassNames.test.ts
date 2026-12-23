/* BUG-639 guard: every stylesheet ends up in one bundle, and a plain rule beats every Tailwind utility (they sit in
   @layer utilities). A page's own `.grid` once gave each `grid` element of the app twelve columns. */
import { describe, expect, it } from 'vitest';

const sheets = import.meta.glob<string>('../**/*.css', { query: '?raw', import: 'default', eager: true });

/* The utilities a page might plausibly pick as a name of its own. `truncate` and `sr-only` are left out: components.css
   and index.css restate them with the utility's own declarations. */
const UTILITIES = [
  'absolute', 'block', 'border', 'contents', 'container', 'fixed', 'flex', 'grid', 'hidden', 'inline', 'invisible',
  'outline', 'relative', 'ring', 'rounded', 'shadow', 'static', 'sticky', 'table', 'transition', 'uppercase', 'visible',
];

function withoutLayers(css: string): string {
  let rest = css.replace(/\/\*[\s\S]*?\*\//g, '');
  for (let start = rest.search(/@layer\s+[\w.-]+\s*\{/); start !== -1; start = rest.search(/@layer\s+[\w.-]+\s*\{/)) {
    let end = rest.indexOf('{', start) + 1;
    for (let depth = 1; depth > 0 && end < rest.length; end += 1) {
      if (rest[end] === '{') depth += 1;
      if (rest[end] === '}') depth -= 1;
    }
    rest = rest.slice(0, start) + rest.slice(end);
  }
  return rest;
}

/* Selectors that begin with a bare utility class, so they reach the whole app; `.landing .grid` would not. */
function leaks(css: string): string[] {
  const selectors = [...withoutLayers(css).matchAll(/(?:^|[{};])\s*([^{};@]+)\{/g)].flatMap((m) => m[1].split(','));
  return selectors.map((s) => s.trim()).filter((s) => UTILITIES.some((u) => new RegExp(`^\\.${u}(?![\\w-])`).test(s)));
}

describe('page stylesheets do not redefine Tailwind utilities (BUG-639)', () => {
  it('finds a bare rule, and not a scoped or a layered one', () => {
    expect(leaks('.a{color:red}\n.grid { display: grid }')).toEqual(['.grid']);
    expect(leaks('@media (max-width: 1px) { .grid > * { order: 1 } }')).toEqual(['.grid > *']);
    expect(leaks('.landing .grid { gap: 0 } .grid-area { gap: 0 } @layer components { .grid { gap: 0 } }')).toEqual([]);
  });

  it.each(Object.entries(sheets))('%s', (_path, css) => {
    expect(leaks(css)).toEqual([]);
  });
});
