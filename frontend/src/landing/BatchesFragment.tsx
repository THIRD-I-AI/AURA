import examples from './examples.json';

/** Text with column names in backticks, those set as code. */
export function WithCode({ text }: { text: string }) {
  return <>{text.split('`').map((part, i) => (i % 2 ? <code key={i}>{part}</code> : part))}</>;
}

/** The hero's example: four real pipeline runs, recorded on the live site. */
export function BatchesFragment() {
  return (
    <section data-ui className="batches" aria-labelledby="batches-h">
      <h2 id="batches-h" className="batches__title">Four batches from one supplier</h2>
      <p className="batches__meta">
        Run through a pipeline on this site on 23 December 2026. The orders are made up; the results are not.
      </p>
      <ol className="batches__list">
        {examples.batches.map((b) => (
          <li key={b.arrived} className="batches__item">
            <p className="batches__arrived"><WithCode text={b.arrived} /></p>
            <p className="batches__did">{b.did}</p>
            <p className="batches__count">
              {b.loaded} loaded{b.held > 0 && <><span className="sr-only">, </span><span className="batches__held">{b.held} held</span></>}
            </p>
          </li>
        ))}
      </ol>
    </section>
  );
}
