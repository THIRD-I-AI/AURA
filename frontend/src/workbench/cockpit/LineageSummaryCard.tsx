/* Lineage & provenance summary card — links out to the full Constellation graph. */

export function LineageSummaryCard() {
  return (
    <div className="aw-panel" data-testid="wb-lineage">
      <div className="aw-panel-head"><div className="aw-panel-title">Lineage &amp; provenance</div></div>
      <div className="py-3.5 px-4 flex flex-col gap-2.5">
        <div className="text-xs text-[var(--text2)] leading-[1.65]">
          See which datasets feed which metrics and findings.
        </div>
        <a href="/app/terminal" className="aw-mono self-start text-2xs font-semibold border border-[var(--accent-bd)] rounded-none py-1.5 px-3 no-underline" style={{ color: 'var(--accent)' }}>Open the graph →</a>
      </div>
    </div>
  );
}
