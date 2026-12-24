import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { auditApi } from '@/audit/auditApi';
import type { Scenario } from '@/audit/types';
import { useAuth } from '@/auth/AuthContext';
import { ThemeToggle } from '@/ui/ThemeToggle';
import { BatchesFragment } from './BatchesFragment';
import { COMPAS } from './compasResult';
import examples from './examples.json';
import { useDocumentScroll } from './useDocumentScroll';
import './landing.css';

// Every claim on this page is one the live site keeps, and every example is a recorded
// run, never a mock-up (BUG-646). The rule is in frontend/CLAUDE.md, and
// aurabackend/tests/test_public_page_examples.py replays the examples.

const COMPAS_ID = 'compas_recidivism';

/** What each shipped scenario tests, and whether its data is real. Keyed by
 *  scenario id so the table stays honest when the API adds or drops one. */
const SCENARIO_FACTS: Record<string, { area: string; data: string; question: string }> = {
  compas_recidivism: { area: 'Criminal justice', data: 'Real ProPublica records', question: 'Race and two-year reoffending' },
  fair_lending: { area: 'Lending', data: 'Made up, known effect', question: 'A high-risk flag and loan approval' },
  healthcare_prior_auth: { area: 'Healthcare', data: 'Made up, known effect', question: 'A non-urgent flag and treatment approval' },
  hiring_fairness: { area: 'Hiring', data: 'Made up, known effect', question: 'A low-fit flag and reaching the next round' },
  insurance_underwriting: { area: 'Insurance', data: 'Made up, known effect', question: 'A high-risk tier and claim approval' },
};

const JOBS = [
  {
    lead: 'Answer a question.',
    line: 'Upload a CSV, Excel, JSON or Parquet file and ask in plain words. You get the answer, its table and the SQL behind them, with a chart where one fits. Where it can, a second calculation checks the numbers.',
  },
  {
    lead: 'Load a new batch.',
    line: 'A pipeline compares each batch with that source’s own history before your steps run. It repairs what the batch proves. Rows it can’t load go to a table of their own, each with the reason.',
  },
  {
    lead: 'Test a cause.',
    line: 'Name an outcome, what may have caused it and what else could explain it. Two methods estimate the effect and four checks try to break it. The result is an audit certificate, signed so that anyone can check nobody changed it.',
  },
];

const METHODS: { kind: string; names: string[] }[] = [
  { kind: 'Repairs, when the batch proves them', names: ['A renamed column', 'Numbers sent as text', 'A new column, kept as it is'] },
  { kind: 'Flags, or holds for you', names: ['Repeated ids', 'More empty cells than usual', 'Text where a number belongs', 'A missing column', 'Values far from their history', 'Amounts in another unit'] },
  { kind: 'Estimates of a cause', names: ['Double machine learning', 'Targeted maximum likelihood', 'Instrumental variables, if you name one', 'Four more through the API'] },
  { kind: 'Checks that try to break it', names: ['Placebo treatment', 'Random common cause', 'Data subset', 'E-value sensitivity'] },
];

function JobExample({ job }: { job: number }) {
  if (job === 0) {
    const { text, sql, rows } = examples.question;
    return (
      <>
        <p className="stage__title">{text}</p>
        <table className="stage__table">
          <thead><tr><th scope="col">Product</th><th scope="col">Average order</th></tr></thead>
          <tbody>
            {rows.map((r) => <tr key={r.product}><td>{r.product}</td><td className="num">${r.average.toFixed(2)}</td></tr>)}
          </tbody>
        </table>
        <pre className="stage__sql"><code>{sql}</code></pre>
        <p className="stage__note">A second calculation gave the same numbers.</p>
      </>
    );
  }
  if (job === 1) {
    const batch = examples.batches[1];
    return (
      <>
        <p className="stage__title">The second batch above</p>
        <dl className="stage__facts">
          <dt>Read</dt><dd>{batch.sent} rows</dd>
          <dt>Repaired</dt><dd><code>order_total</code> back to <code>amount</code>, <code>qty</code> from text to numbers</dd>
          <dt>Held</dt><dd>{batch.held} rows, because a <code>qty</code> such as <code>N/A</code> is not a number</dd>
          <dt>Loaded</dt><dd>{batch.loaded} rows</dd>
        </dl>
      </>
    );
  }
  return (
    <>
      <p className="stage__title">Does race change who reoffends within two years?</p>
      <table className="stage__table">
        <caption>{COMPAS.records} real court records, effect in percentage points</caption>
        <thead><tr><th scope="col">Estimate</th><th scope="col">Effect</th><th scope="col">95% interval</th></tr></thead>
        <tbody>
          <tr><td>Raw gap, unadjusted</td><td className="num">{COMPAS.rawGap}</td><td className="num">—</td></tr>
          {COMPAS.estimates.map((e) => (
            <tr key={e.method}><td>{e.method}</td><td className="num">{e.point}</td><td className="num">{e.ci}</td></tr>
          ))}
          {COMPAS.checks.map((c) => (
            <tr key={c.name}><td>{c.name}</td><td colSpan={2} className="num">{c.result}</td></tr>
          ))}
        </tbody>
      </table>
      <p className="stage__note">{COMPAS.verdict}</p>
    </>
  );
}

function useReveal() {
  useEffect(() => {
    const els = document.querySelectorAll<HTMLElement>('.landing [data-reveal]');
    if (typeof IntersectionObserver === 'undefined') {
      els.forEach((el) => el.classList.add('is-in'));
      return;
    }
    const io = new IntersectionObserver((entries) => {
      for (const e of entries) if (e.isIntersecting) { e.target.classList.add('is-in'); io.unobserve(e.target); }
    }, { rootMargin: '0px 0px -10% 0px', threshold: 0.1 });
    els.forEach((el) => io.observe(el));
    return () => io.disconnect();
  }, []);
}

async function keyFingerprint(pem: string): Promise<string> {
  const b64 = pem.replace(/-----[^-]+-----/g, '').replace(/\s+/g, '');
  const raw = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', raw));
  const hex = Array.from(digest.slice(0, 8), (b) => b.toString(16).padStart(2, '0')).join('');
  return hex.match(/.{4}/g)!.join(' ');
}

export function LandingPage() {
  const navigate = useNavigate();
  const { user } = useAuth();
  const [scenarios, setScenarios] = useState<Scenario[] | null>(null);
  const [scenarioError, setScenarioError] = useState(false);
  const [launching, setLaunching] = useState<string | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [job, setJob] = useState(0);
  const [email, setEmail] = useState('');
  const [verifyHash, setVerifyHash] = useState('');
  const [fingerprint, setFingerprint] = useState<string | null>(null);
  const jobRefs = useRef<(HTMLDivElement | null)[]>([]);

  useDocumentScroll();
  useReveal();

  const loadScenarios = () => {
    setScenarioError(false);
    auditApi.listScenarios().then(setScenarios).catch(() => setScenarioError(true));
  };
  useEffect(loadScenarios, []);

  useEffect(() => {
    auditApi.publicKey().then((k) => keyFingerprint(k.public_key_pem)).then(setFingerprint).catch(() => setFingerprint(null));
  }, []);

  useEffect(() => {
    if (typeof IntersectionObserver === 'undefined') return;
    const io = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting) setJob(Number((e.target as HTMLElement).dataset.job));
      }
    }, { rootMargin: '-45% 0px -45% 0px' });
    jobRefs.current.forEach((el) => el && io.observe(el));
    return () => io.disconnect();
  }, []);

  const run = async (id: string) => {
    if (!user) {
      navigate('/signup', { state: { next: 'audit', scenario: id } });
      return;
    }
    setLaunching(id);
    setRunError(null);
    try {
      const { job_id } = await auditApi.runScenario(id);
      navigate(`/audit/${job_id}`);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      // BUG-255: a failed run names its own cause and keeps the list on screen.
      setRunError(/^HTTP 401/.test(message)
        ? 'Sign in to run an example.'
        : /^HTTP 429/.test(message)
          ? 'Too many examples are running. Try again in a moment.'
          : 'The example could not be started. Try again.');
      setLaunching(null);
    }
  };

  const startSignup = (e: React.FormEvent) => {
    e.preventDefault();
    // Router state, not a query string: an address in a URL ends up in logs.
    navigate('/signup', { state: { email } });
  };

  const verify = (e: React.FormEvent) => {
    e.preventDefault();
    const hash = verifyHash.trim().toLowerCase();
    if (/^[0-9a-f]{16,128}$/.test(hash)) navigate(`/verify/${hash}`);
  };

  return (
    <div className="landing" data-testid="landing">
      <a className="landing__skip" href="#main">Skip to content</a>

      {/* ── Hero ─────────────────────────────────────────────────── */}
      <header className="hero">
        <div className="hero__left">
          <Link to="/" className="landing__mark" aria-label="AURA home">AURA</Link>
          <div className="hero__copy">
            <h1 className="hero__title lines">
              <span className="line"><span data-line>Data work</span></span>{' '}
              <span className="line"><span data-line>you can check</span></span>
            </h1>
            <p className="hero__lead" data-arrive>
              Ask questions about a file in plain words. Have each new batch checked before it
              loads. Test whether one thing caused another. You see the query, the repair or the method
              that AURA used.
            </p>
            <div className="hero__actions" data-arrive>
              {user
                ? <Link className="btn btn--accent" to="/workbench">Open workspace</Link>
                : <Link className="btn btn--accent" to="/signup">Create an account</Link>}
              <a className="link" href="#jobs">See what it does</a>
            </div>
          </div>
        </div>
        <div className="hero__right">
          <nav className="hero__nav" aria-label="Account">
            <ThemeToggle />
            {!user && <Link className="link" to="/login">Sign in</Link>}
          </nav>
          <BatchesFragment />
        </div>
      </header>

      <main id="main">
        {/* ── Three jobs: pinned example ─────────────────────────── */}
        <section id="jobs" className="how landing__grid" aria-labelledby="jobs-h">
          <div className="how__steps">
            <h2 id="jobs-h" className="section-title">Three jobs, one place</h2>
            {JOBS.map((j, i) => (
              <div
                key={j.lead}
                ref={(el) => { jobRefs.current[i] = el; }}
                data-job={i}
                className={`how__step ${job === i ? 'is-active' : ''}`}
              >
                <h3 className="how__lead">{j.lead}</h3>
                <p className="how__line">{j.line}</p>
                {i === 0 && (
                  <p className="how__line">
                    <a className="link link--shown" href="/landing/orders.csv" download>Get the file</a> behind this example and ask it yourself.
                  </p>
                )}
                {/* Phones: no pinned stage over the text; each job shows its own example. */}
                <div data-ui className="stage how__inline" aria-hidden="true"><JobExample job={i} /></div>
              </div>
            ))}
          </div>
          <div className="how__stage">
            <div data-ui className="stage" aria-live="polite">
              <JobExample job={job} />
            </div>
          </div>
        </section>

        {/* ── What it repairs, flags and tests ───────────────────── */}
        <section className="proof landing__grid" aria-labelledby="proof-h">
          <h2 id="proof-h" className="section-title proof__title" data-reveal>What it repairs, flags and tests</h2>
          <div className="proof__cols" data-reveal>
            {METHODS.map((m) => (
              <ul key={m.kind} className="proof__col">
                <li className="proof__kind">{m.kind}</li>
                {m.names.map((n) => <li key={n}>{n}</li>)}
              </ul>
            ))}
          </div>
        </section>

        {/* ── List: the five examples ────────────────────────────── */}
        <section className="scenarios landing__grid" aria-labelledby="scen-h">
          <h2 id="scen-h" className="scenarios__title" data-reveal>
            <span className="scenarios__indent">Five tests of a cause,</span> ready to run
          </h2>
          <figure className="scenarios__photo" data-reveal>
            <img
              src="/landing/ft-lauderdale-fl-courthouse-broward-county-11.jpg"
              width={1920}
              height={1280}
              alt="The Broward County Judicial Complex in Fort Lauderdale, behind royal palms"
              loading="lazy"
              decoding="async"
            />
            <figcaption>Broward County, Florida, where the COMPAS records were collected.</figcaption>
          </figure>
          <div className="scenarios__table" data-reveal>
            {runError && <p role="alert" data-testid="scenario-run-error" className="landing__error">{runError}</p>}
            {scenarioError && (
              <p className="landing__error" data-testid="scenarios-error">
                The list did not load. <button type="button" className="link link--shown" onClick={loadScenarios}>Try again</button>
              </p>
            )}
            {!scenarios && !scenarioError && <p className="scenarios__loading" data-testid="scenarios-loading">Loading the examples…</p>}
            {scenarios && (
              <table>
                <caption className="sr-only">Example tests</caption>
                <thead>
                  <tr><th scope="col">Area</th><th scope="col">Question</th><th scope="col">Data</th><th scope="col"><span className="sr-only">Run</span></th></tr>
                </thead>
                <tbody>
                  {scenarios.map((s) => {
                    const facts = SCENARIO_FACTS[s.id];
                    return (
                      <tr key={s.id} data-testid={`scenario-row-${s.id}`}>
                        <td className="scenarios__kind">{facts?.area ?? s.vertical}</td>
                        <td>{facts?.question ?? s.title}</td>
                        <td className="scenarios__data">{facts?.data ?? ''}</td>
                        <td className="scenarios__run">
                          <button type="button" className="link" onClick={() => run(s.id)} disabled={launching !== null}
                            aria-label={`Run the ${s.title} example`}>
                            {launching === s.id ? 'Starting…' : 'Run →'}
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            <p className="scenarios__more">
              Have a file of your own? <Link className="link link--shown" to="/audit/new">Test a cause in it</Link>
            </p>
          </div>
        </section>

        {/* ── CTA: a sentence with a blank ───────────────────────── */}
        <section className="cta" aria-labelledby="cta-h">
          <h2 id="cta-h" className="section-title">Start with a file you have</h2>
          <form className="cta__form" onSubmit={startSignup}>
            <p className="cta__sentence">
              Open a workspace for{' '}
              <label className="sr-only" htmlFor="cta-email">Work email</label>
              <input
                id="cta-email"
                type="email"
                required
                autoComplete="email"
                placeholder="you@work.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />{' '}
              <button type="submit" className="cta__go">today</button>
            </p>
            <p className="cta__note">We ask for a name, an email and a password.</p>
          </form>
          <div data-ui className="cta__facts" role="group" aria-labelledby="ai-h">
            <h3 id="ai-h" className="cta__facts-title">What an outside AI model sees</h3>
            <dl>
              <dt>Chat and pipeline drafts</dt><dd>Your request, the column names, a few sample rows and, in chat, part of the result.</dd>
              <dt>A file with no header row</dt><dd>A few of its rows, to name the columns.</dd>
              <dt>Checks and repairs</dt><dd>Nothing. They use rules and statistics.</dd>
              <dt>Tests of a cause</dt><dd>The finished figures and the column names, not your rows.</dd>
            </dl>
          </div>
        </section>
      </main>

      {/* ── Footer of tiles ──────────────────────────────────────── */}
      <footer className="tiles">
        <div className="tile tile--statement">
          <p>Ask a question, load a batch, test a cause.</p>
          <p className="tile__small">© 2026 AURA</p>
        </div>
        <nav className="tile tile--nav" aria-label="Footer">
          <ul>
            <li><Link className="link" to="/signup">Create an account</Link></li>
            <li><Link className="link" to="/login">Sign in</Link></li>
            <li><button type="button" className="link" onClick={() => run(COMPAS_ID)}>Run the COMPAS example</button></li>
            <li><Link className="link" to="/audit/new">Test a cause in your own file</Link></li>
          </ul>
        </nav>
        <div className="tile tile--key">
          <p>Key that signs certificates</p>
          <p className="tile__key" data-testid="key-fingerprint">{fingerprint ? <code>{fingerprint}</code> : 'Unavailable right now'}</p>
          <p className="tile__small">SHA-256 of the live ED25519 public key</p>
        </div>
        <form className="tile tile--verify" onSubmit={verify}>
          <label htmlFor="verify-hash">Verify a certificate</label>
          <input id="verify-hash" value={verifyHash} onChange={(e) => setVerifyHash(e.target.value)} placeholder="Paste its hash" spellCheck={false} />
          <button type="submit" className="link">Check →</button>
        </form>
        <div className="tile tile--word" aria-hidden="true">AURA</div>
        <Link className="tile tile--accent" to={user ? '/workbench' : '/signup'}>
          <span>{user ? 'Open workspace' : 'Create an account'}</span>
          <svg viewBox="0 0 48 48" width="48" height="48" aria-hidden="true"><path d="M10 38 38 10M16 10h22v22" fill="none" stroke="currentColor" strokeWidth="4" /></svg>
        </Link>
        <p className="tile tile--credits"><span className="tile__credits-text">
          Photograph: “Ft. Lauderdale, FL, Courthouse, Broward County” by Georgia Guercio,{' '}
          <a className="link" href="https://creativecommons.org/licenses/by-sa/3.0/" rel="license noreferrer" target="_blank">CC BY-SA 3.0</a>, via Wikimedia Commons.
        </span></p>
      </footer>
    </div>
  );
}
