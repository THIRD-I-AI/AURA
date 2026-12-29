/* AURA Workbench — Terminal-authority cockpit (Phase 6).
   One shell, four nav groups, a dense cockpit board, ⌘K palette, and a live
   System Radar hero. Dark-first, mono-first, sharp-cornered, green-signal —
   no theme toggle (theme_honesty). Live wiring where the platform already
   has the API (Ask AURA → commander SSE, ledger chip → /audit/ledger/verify,
   health + pipelines polled so new state reflects on its own); design seed
   data elsewhere so every panel renders.
   The single authenticated app — the real /login gates it (ProtectedRoute), so
   it boots straight in with one shared session; the classic /app shell is gone.

   Composition root: state and side effects (fetch/poll loops, boot sequence,
   ⌘K keybind) live here; shell chrome (Topbar/Nav, CommandPalette,
   Toast) and each cockpit board card live in their own files under
   ./cockpit/ — see BUG-029 item 7 for why this split happened. */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../auth/AuthContext';
import {
  API_BASE_URL,
  analyticsService,
  authFetch,
  getCurrentWorkspaceId,
  APPROVAL_DAYS,
  healingService,
  streamingService,
  systemService,
  uploadService,
} from '../services/api';
import { motion } from 'motion/react';
import { deckSwitch, maybe } from '../lib/motion';
import { VIEW_REGISTRY } from './viewRegistry';
import { ViewHost } from './views';
import { radarServices, type RadarService, type SystemRadarModel, type Severity } from '../components/radar';
import { NAV_GROUPS } from './navConfig';
import { WorkbenchTopbar } from './WorkbenchTopbar';
import { WorkbenchNav } from './WorkbenchNav';
import { CommandPalette, type Command } from './CommandPalette';
import { ToastProvider, useToast } from '../contexts/ToastContext';
import ToastContainer from '../components/ui/Toast';
import { CockpitStats, type Stat } from './cockpit/CockpitStats';
import { LiveRadarPanel } from './cockpit/LiveRadarPanel';
import { AskAuraChat } from './cockpit/AskAuraChat';
import { ForensicAuditPanel } from './cockpit/ForensicAuditPanel';
import { CF_STAGES } from './cockpit/cfStages';
import { HealingQueueApprovals } from './cockpit/HealingQueueApprovals';
import { PipelinesStreamingPanel } from './cockpit/PipelinesStreamingPanel';
import { LineageSummaryCard } from './cockpit/LineageSummaryCard';
import { QueryHistoryTable } from './cockpit/QueryHistoryTable';
import { SessionEventsFeed } from './cockpit/SessionEventsFeed';
import type { Heal, FeedEv, HistoryEntry, CfState } from './cockpit/types';
import { checkResult, sourceName } from './healing';
import './workbench.css';

const now = () => new Date().toTimeString().slice(0, 5);

export default function Workbench() {
  /* Toast provider lives here, above the one component that consumes it, so
     the whole shell (including ViewHost's classic pages) shares a single
     queued toast — see BUG-148 for the three-independent-systems bug this
     replaced. */
  return (
    <ToastProvider>
      <WorkbenchInner />
    </ToastProvider>
  );
}

function WorkbenchInner() {
  /* ProtectedRoute guarantees a real authenticated session before this mounts,
     so there is no inner login — the cockpit boots straight in. */
  const { logout } = useAuth();
  const navigate = useNavigate();
  const toast = useToast();
  const [nav, setNav] = useState('Cockpit');
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false); // mobile nav drawer (<860px)
  const [navCollapsed, setNavCollapsed] = useState(false); // desktop icon-only rail
  const [paletteQ, setPaletteQ] = useState('');
  /* NO seeded/dummy data: every panel below starts empty and fills from the
     platform's real APIs (or shows an honest empty/offline state). */
  const [healing, setHealing] = useState<Heal[]>([]);
  // BUG-255: 'loading' until the first answer; 'error' when the queue cannot be read.
  // Without it a failed fetch showed "Pending approvals 0 · queue clear" in green.
  const [healingState, setHealingState] = useState<'loading' | 'ok' | 'error'>('loading');
  const [cf, setCf] = useState<CfState>({ status: 'idle' });
  const [feed, setFeed] = useState<FeedEv[]>([]);
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const [ledger, setLedger] = useState<{ no: string; hash: string; intact: boolean } | null>(null);
  const [services, setServices] = useState<RadarService[] | null>(null);
  const [files, setFiles] = useState<number | null>(null);
  // BUG-398: a failed GET /files left `files` null and the tile skeleton spinning forever.
  const [filesError, setFilesError] = useState(false);
  const [pipelines, setPipelines] = useState<Array<{ name: string; status: string }> | null>(null);
  const [gatewayUp, setGatewayUp] = useState<boolean | null>(null);
  const [ledgerDown, setLedgerDown] = useState(false);
  // BUG-255: why the ledger could not be verified -- an HTTP error is not an outage.
  const [ledgerNote, setLedgerNote] = useState('ledger service offline');
  const [pipelinesError, setPipelinesError] = useState(false);

  const paletteInput = useRef<HTMLInputElement>(null);
  const cfBusy = useRef(false);

  // Stable identity so the memoized SystemRadar isn't re-rendered every poll —
  // toast's own object identity is not stable across renders, so read it
  // through a ref rather than depending on it directly.
  const toastRef = useRef(toast);
  toastRef.current = toast;
  const onRadarService = useCallback((id: string) => toastRef.current.info(`service · ${id}`), []);

  const pushFeed = useCallback((k: string, color: string, t: string) => {
    setFeed((f) => [{ time: now(), k, color, t }, ...f].slice(0, 8));
  }, []);

  /* Real data, fetched once the app view mounts. Every failure degrades to an
     honest empty/offline state — nothing is fabricated. */
  useEffect(() => {
    // Ledger verify is tenant-scoped (tenant from the verified JWT), so the
    // bearer must ride along — a bare fetch 401s and looked like an outage.
    authFetch(`${API_BASE_URL}/counterfactual/audit/ledger/verify`)
      .then((r) => {
        if (r.ok) return r.json();
        setLedgerNote(r.status === 403 ? 'no access to the ledger' : `ledger check failed (HTTP ${r.status})`);
        return null;
      })
      .then((j) => {
        if (j && typeof j.count === 'number') {
          const mr = String(j.merkle_root || '');
          setLedger({ no: '#' + j.count.toLocaleString(), hash: mr ? mr.slice(0, 4) + '…' + mr.slice(-4) : '—', intact: !!j.ok });
          pushFeed('AUDIT', 'var(--accent)', `ledger verified · ${j.count} records · chain ${j.ok ? 'intact' : 'BROKEN'}`);
        } else {
          setLedgerDown(true);
        }
      })
      .catch(() => setLedgerDown(true));
    uploadService.getUploadedFiles().then((f) => setFiles(f.length)).catch(() => setFilesError(true));
    analyticsService.getQueryHistory()
      .then((rows: unknown) => {
        // BUG-393: GET /query-history answers {success, queries, total} with rows shaped
        // {prompt, sql, status, rows, executionTime, timestamp}; this read an array or a
        // .history key and never showed any saved history.
        const list = Array.isArray(rows) ? rows : (rows as { queries?: unknown[] })?.queries ?? [];
        setHistory((list as Array<Record<string, unknown>>).slice(0, 8).map((r) => ({
          time: String(r.timestamp ?? r.time ?? '').slice(11, 16) || '—',
          q: String(r.prompt ?? r.sql ?? r.query ?? '(query)').slice(0, 64),
          engine: String(r.engine ?? 'DuckDB'),
          status: String(r.status ?? 'completed'),
          cost: String(r.cost ?? '—'),
          dur: typeof r.executionTime === 'number' ? `${((r.executionTime as number) / 1000).toFixed(1)}s` : '—',
          by: String(r.user ?? r.by ?? 'you'),
        })));
      })
      .catch(() => undefined);
  }, [pushFeed]);

  /* ── Reactive pulse ──────────────────────────────────────────────────
     Health, pipelines, and pending recoveries are POLLED, not fetched once,
     so new pipelines, changed service health, and fresh drift/recovery
     events reflect on their own — the radar and cockpit stay live without a
     manual refresh. Every request is abortable and every failure degrades to
     an honest state (offline gateway, empty pipelines) instead of throwing.
     A single in-flight guard prevents overlap on a slow network. */
  useEffect(() => {
    const root = API_BASE_URL.replace(/\/api\/v1$/, '');
    let alive = true;
    let inFlight = false;

    const pulse = async () => {
      if (!alive || inFlight) return;
      inFlight = true;
      const ac = new AbortController();
      const timer = setTimeout(() => ac.abort(), 8000);
      try {
        // Not awaited until the end: with a service down the gateway needs seconds to answer.
        const servicesRead = systemService.health().then(radarServices).then(
          (read) => { if (alive) setServices(read); },
          // Keep the last-known services on the radar, but no longer call them healthy.
          () => { if (alive) setServices((known) => known && known.map((s) => ({ ...s, up: null }))); },
        );

        try {
          const r = await fetch(`${root}/health`, { signal: ac.signal });
          if (!alive) return;
          setGatewayUp(r.ok);
        } catch (e) {
          if (alive && (e as Error)?.name !== 'AbortError') setGatewayUp(false);
        }

        // Pending recoveries → healing deck + radar drift/recovery signal.
        try {
          const pending = await healingService.pending();
          if (alive) setHealing(pending.map((p) => ({
            id: p.id,
            title: sourceName(p),
            check: checkResult(p),
            safe: p.validation_passed === true,
            sub: p.diagnosis || 'The data changed; no explanation was recorded.',
            repair: p,
            state: 'pending' as const,
          })));
          if (alive) setHealingState('ok');
        } catch {
          // keep last-known healing rows, but say the queue could not be read
          if (alive) setHealingState('error');
        }

        // Streaming pipelines → new pipelines appear on their own.
        try {
          const r = await streamingService.list();
          if (alive) setPipelines((r.pipelines ?? []).slice(0, 6).map((p) => ({
            name: (p as { name?: string; pipeline_id?: string }).name ?? (p as { pipeline_id?: string }).pipeline_id ?? 'pipeline',
            status: String((p as { state?: string; status?: string }).state ?? (p as { status?: string }).status ?? 'unknown'),
          })));
          if (alive) setPipelinesError(false);
        } catch {
          // BUG-255: a first poll that failed left `pipelines` null -> skeleton forever.
          if (alive) setPipelinesError(true);
        }

        await servicesRead;
      } finally {
        clearTimeout(timer);
        inFlight = false;
      }
    };

    pulse();
    const id = setInterval(pulse, 10000);
    const onVis = () => { if (document.visibilityState === 'visible') pulse(); };
    document.addEventListener('visibilitychange', onVis);
    return () => { alive = false; clearInterval(id); document.removeEventListener('visibilitychange', onVis); };
  }, []);


  /* ⌘K palette. */
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setPaletteOpen(true); setTimeout(() => paletteInput.current?.focus(), 30); }
      if (e.key === 'Escape') setPaletteOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  /* Runs the REAL one-click forensic audit (signed report → ledger). The
     stage list animates only while the real request is in flight. Stays here
     (not in ForensicAuditPanel) because the command palette's "Run
     forensic demo audit" entry calls this same function. */
  const runCf = async () => {
    // Ref guard, not a `cf` closure read: the palette memo holds a stale
    // runCf reference, so the in-flight check must not rely on captured state.
    if (cfBusy.current) return;
    cfBusy.current = true;
    setCf({ status: 'running', stageIdx: 0 });
    const t = setInterval(() => {
      setCf((c) => (c.status === 'running' && c.stageIdx < CF_STAGES.length - 1 ? { status: 'running', stageIdx: c.stageIdx + 1 } : c));
    }, 700);
    try {
      // Endpoint is currently anonymous, but send the bearer anyway: the audit it
      // signs is chained under the caller's tenant, and every sibling call here
      // already carries it. A bare fetch is how the job endpoints silently 401'd.
      const r = await authFetch(`${API_BASE_URL}/counterfactual/audit/financial/demo`);
      if (!r.ok) throw new Error(`audit service replied ${r.status}`);
      const j = await r.json();
      const hash = typeof j.record_hash === 'string' ? j.record_hash : null;
      setCf({
        status: 'done',
        nFindings: typeof j.n_findings === 'number' ? j.n_findings : Array.isArray(j.findings) ? j.findings.length : null,
        materiality: j.materiality_threshold != null ? String(j.materiality_threshold) : null,
        hash,
        verifyUrl: hash ? `/verify/${hash}` : null,
        raw: JSON.stringify({ record_hash: j.record_hash, n_findings: j.n_findings, signature_status: j.signature_status, dataset_fingerprint: j.dataset_fingerprint }, null, 1),
      });
      pushFeed('AUDIT', 'var(--accent)', `signed forensic audit → ledger · ${String(j.record_hash ?? '').slice(0, 12)}…`);
      toast.success('Audit complete — record signed to ledger');
    } catch (e) {
      setCf({ status: 'error', message: e instanceof Error ? e.message : 'audit service unreachable' });
    } finally {
      clearInterval(t);
      cfBusy.current = false;
    }
  };

  /* Real S41 decisions: approve runs the repair on every new batch, reject drops it.
     Both are saved with the caller's name and the time; neither is signed (BUG-643). */
  const decideHeal = async ({ id, title, repair }: Heal, ok: boolean) => {
    try {
      if (ok) await healingService.approve(repair, 'workbench-ui'); else await healingService.reject(repair, 'workbench-ui', 'rejected from workbench');
      const approved = repair.proposal ? `✓ Approved for ${APPROVAL_DAYS} days` : '✓ Approved: it runs on every new batch';
      setHealing((hs) => hs.map((h) => h.id === id ? {
        ...h, state: ok ? 'deployed' : 'rejected',
        resolution: ok ? approved : repair.changes_data ? '✕ Rejected: the data stays as it is' : '✕ Dismissed',
      } : h));
      const verb = ok ? 'approved' : repair.changes_data ? 'rejected' : 'dismissed';
      pushFeed('HEAL', 'var(--warn)', `${verb} a repair for ${title}`);
      if (ok) toast.success('Repair approved');
      else toast.warning(`Repair ${verb}`);
    } catch (e) {
      toast.error('Decision failed', { message: e instanceof Error ? e.message : 'service unreachable' });
    }
  };

  const pendingCount = healing.filter((h) => h.state === 'pending').length;
  const unhealthy = (services ?? []).filter((s) => s.up === false).map((s) => s.id);
  const dash = { value: '—', subColor: 'var(--text3)' };
  const stats: Stat[] = [
    {
      label: 'Services healthy',
      value: services?.every((s) => s.up !== null) ? `${services.length - unhealthy.length}/${services.length}` : dash.value,
      sub: gatewayUp === false ? 'gateway offline' : unhealthy.length > 0 ? `${unhealthy.join(', ')} not healthy` : gatewayUp ? 'gateway up' : 'checking…',
      subColor: gatewayUp === false || unhealthy.length > 0 ? 'var(--danger)' : gatewayUp ? 'var(--accent)' : 'var(--text3)',
      loading: gatewayUp === null && services === null,
    },
    { label: 'Datasets loaded', value: files != null ? String(files) : dash.value, sub: filesError ? 'unavailable' : 'workspace uploads', subColor: filesError ? 'var(--warn)' : 'var(--text3)', loading: files == null && !filesError },
    { label: 'Ledger records', value: ledger ? ledger.no.replace('#', '') : dash.value, sub: ledger ? `chain ${ledger.intact ? 'intact' : 'BROKEN'}` : ledgerDown ? ledgerNote : 'verifying…', subColor: ledger?.intact === false ? 'var(--danger)' : ledgerDown ? 'var(--warn)' : 'var(--accent)', loading: !ledger && !ledgerDown },
    { label: 'Recent queries', value: String(history.length), sub: 'this workspace', subColor: 'var(--text3)', loading: false },
    { label: 'Pending approvals', value: healingState === 'error' ? dash.value : String(pendingCount), sub: healingState === 'error' ? 'queue unavailable' : pendingCount > 0 ? 'healing queue' : 'queue clear', subColor: healingState === 'error' || pendingCount > 0 ? 'var(--warn)' : 'var(--accent)', loading: healingState === 'loading' },
    { label: 'Pipelines', value: pipelines && !pipelinesError ? String(pipelines.length) : dash.value, sub: pipelinesError ? 'unavailable' : pipelines?.length ? 'streaming' : 'none defined', subColor: pipelinesError ? 'var(--warn)' : 'var(--text3)', loading: pipelines == null && !pipelinesError },
  ];
  /* Header status is DERIVED from live health, never asserted. Claiming
     "verified" while the gateway or ledger is down would be an audit-trust
     lie — the pill degrades honestly. */
  const systemStatus: { label: string; tone: 'ok' | 'warn' | 'danger' | 'idle' } =
    gatewayUp === false ? { label: 'GATEWAY OFFLINE', tone: 'danger' }
    : ledger?.intact === false ? { label: 'LEDGER CHAIN BROKEN', tone: 'danger' }
    : unhealthy.length > 0 ? { label: `${unhealthy.length} SERVICE${unhealthy.length > 1 ? 'S' : ''} NOT HEALTHY`, tone: 'danger' }
    : ledgerDown ? { label: 'LEDGER NOT VERIFIED', tone: 'warn' }
    : gatewayUp && ledger?.intact && services?.every((s) => s.up) ? { label: 'ALL SYSTEMS VERIFIED', tone: 'ok' }
    : { label: 'VERIFYING…', tone: 'idle' };
  const statusColor = systemStatus.tone === 'ok' ? 'var(--accent)' : systemStatus.tone === 'danger' ? 'var(--danger)' : systemStatus.tone === 'warn' ? 'var(--warn)' : 'var(--text3)';
  const statusBg = systemStatus.tone === 'ok' ? 'var(--accent-dim)' : systemStatus.tone === 'danger' ? 'var(--danger-dim)' : systemStatus.tone === 'warn' ? 'var(--warn-dim)' : 'transparent';

  /* Live System Radar model — derived purely from state already polled above,
     so it reflects new pipelines, changed health, and fresh drift on its own.
     Sources = streaming pipelines; a pipeline referenced by a pending recovery
     inherits that recovery's severity and shows a live recovery arc. */
  const radarModel: SystemRadarModel = useMemo(() => {
    const pendingBySource = new Map<string, boolean>();
    for (const h of healing) {
      if (h.state === 'pending') pendingBySource.set(h.title, h.safe);
    }
    const sevFor = (name: string): { severity: Severity; recovering: boolean } => {
      if (!pendingBySource.has(name)) return { severity: 'none', recovering: false };
      // A pending recovery that failed validation is the most urgent.
      return { severity: pendingBySource.get(name) === false ? 'critical' : 'high', recovering: true };
    };
    const runToSev: Record<string, Severity> = { failed: 'critical', error: 'critical' };
    return {
      core: 'AURA',
      gatewayUp,
      services: services ?? [],
      sources: (pipelines ?? []).map((p) => {
        const drift = sevFor(p.name);
        const runSev = runToSev[p.status.toLowerCase()];
        return {
          id: p.name,
          label: p.name.slice(0, 12),
          severity: runSev ?? drift.severity,
          recovering: drift.recovering,
        };
      }),
    };
  }, [gatewayUp, services, pipelines, healing]);

  /* ONE app: the cockpit is the live board; every other nav mounts the full
     classic module inside this shell (views.tsx registry). Stubs remain only
     for modules that don't exist anywhere yet. */
  const isCockpit = nav === 'Cockpit';
  const hasView = !isCockpit && Boolean(VIEW_REGISTRY[nav]);
  const showChat = isCockpit;
  const showCf = isCockpit;
  const showHealing = isCockpit;
  const showPipes = isCockpit;
  const showLineage = isCockpit;
  const showHistory = isCockpit;
  const showStub = !isCockpit && !hasView;

  /* Terminal is a full-screen route (a shared authenticated session), not an
     inline view — selecting it navigates; every other nav mounts inline. */
  const selectNav = (name: string) => {
    if (name === 'Terminal') navigate('/app/terminal');
    else setNav(name);
  };

  const commands: Command[] = useMemo(() => {
    const q = paletteQ.toLowerCase();
    const navs = NAV_GROUPS.flatMap(([, items]) => items);
    const all = [
      ...navs.map((n) => ({ title: 'Go to ' + n, hint: 'NAV', run: () => { selectNav(n); setPaletteOpen(false); } })),
      // BUG-517: runCf is the forensic financial demo audit (not a counterfactual)
      // and its progress/result render only on the Cockpit's ForensicAuditPanel.
      { title: 'Run forensic demo audit', hint: 'JOB', run: () => { setNav('Cockpit'); setPaletteOpen(false); runCf(); } },
      { title: 'Sign out', hint: 'AUTH', run: () => { logout(); setPaletteOpen(false); } },
    ];
    return all.filter((c) => c.title.toLowerCase().includes(q)).slice(0, 9);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paletteQ]);

  /* ── app ── */
  return (
    /* height (not min-height) bounds the shell so topbar+nav stay pinned and
       ONLY the main column scrolls — the design's cockpit scroll model. */
    <div className="aw h-screen overflow-hidden" data-testid="wb-app">
      <a href="#wb-main" className="skip-link">Skip to main content</a>
      <WorkbenchTopbar
        onToggleNav={() => setNavOpen((o) => !o)}
        gatewayUp={gatewayUp}
        onOpenPalette={() => { setPaletteOpen(true); setTimeout(() => paletteInput.current?.focus(), 30); }}
        onOpenAccount={() => setNav('Account')}
      />

      <div className="flex flex-1 min-h-0">
        <div className={`aw-backdrop${navOpen ? ' aw-open' : ''}`} onClick={() => setNavOpen(false)} />
        <WorkbenchNav
          navOpen={navOpen}
          onCloseNav={() => setNavOpen(false)}
          navCollapsed={navCollapsed}
          onToggleCollapsed={() => setNavCollapsed((c) => !c)}
          nav={nav}
          selectNav={selectNav}
          pendingCount={pendingCount}
          ledger={ledger}
          ledgerDown={ledgerDown}
        />

        {/* main */}
        <main id="wb-main" tabIndex={-1} className="aw-main flex-1 min-w-0 flex flex-col gap-4 overflow-y-auto pt-6 pb-7 px-[26px]">
          <div className="flex flex-col gap-1.5">
            <div className="aw-mono text-2xs text-[var(--text3)] flex items-center gap-1.5">
              <span>{getCurrentWorkspaceId()}</span><span aria-hidden="true">/</span><span className="text-[var(--text2)]">{nav}</span>
            </div>
            <div className="flex items-center gap-3.5">
              <div className="aw-display font-semibold text-2xl">{nav}</div>
              <div className="aw-chip flex items-center gap-1.5 tracking-[0.08em]" role="status" aria-live="polite" aria-atomic="true" aria-label={`System status: ${systemStatus.label}`} style={{ fontWeight: 600, color: statusColor, background: statusBg, border: `1px solid ${systemStatus.tone === 'ok' ? 'var(--accent-bd)' : statusColor}` }}><span aria-hidden="true" className="w-[5px] h-[5px] rounded-full animate-[awpulse_2.4s_infinite]" style={{ background: statusColor }} />{systemStatus.label}</div>
            </div>
          </div>

          <motion.div
            key={nav}
            variants={maybe(deckSwitch)}
            initial="hidden"
            animate="visible"
            className="flex flex-col gap-4 min-h-0"
          >
          {nav === 'Cockpit' && <CockpitStats stats={stats} />}

          {nav === 'Cockpit' && (
            <LiveRadarPanel radarModel={radarModel} gatewayUp={gatewayUp} onServiceClick={onRadarService} />
          )}

          <div className="grid grid-cols-[repeat(auto-fit,minmax(min(470px,100%),1fr))] gap-4 items-start">
            {showChat && <AskAuraChat pushFeed={pushFeed} setHistory={setHistory} />}
            {showCf && <ForensicAuditPanel cf={cf} runCf={runCf} selectNav={selectNav} />}
          </div>

          <div className="grid grid-cols-[repeat(auto-fit,minmax(min(380px,100%),1fr))] gap-4 items-start">
            {showHealing && <HealingQueueApprovals state={healingState} healing={healing} pendingCount={pendingCount} decideHeal={decideHeal} />}
            {showPipes && <PipelinesStreamingPanel pipelines={pipelines} onDefinePipeline={() => setNav('Pipelines')} />}
            {showLineage && <LineageSummaryCard />}
          </div>

          {showHistory && <QueryHistoryTable history={history} />}

          {nav === 'Cockpit' && <SessionEventsFeed feed={feed} />}

          {hasView && <ViewHost nav={nav} onNavigate={setNav} />}

          {showStub && (
            <div className="bg-[var(--surface)] border border-dashed border-[var(--border)] rounded-none p-9 flex flex-col items-center gap-2.5 text-center" data-testid="wb-stub">
              <div className="aw-display font-semibold text-sm">{nav}</div>
              <div className="text-sm text-[var(--text2)] max-w-[460px] leading-[1.6]">This module has no panel yet. Nothing is being shown for it — no data is implied.</div>
            </div>
          )}
          </motion.div>
        </main>
      </div>

      <CommandPalette
        paletteOpen={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        paletteQ={paletteQ}
        setPaletteQ={setPaletteQ}
        paletteInput={paletteInput}
        commands={commands}
      />

      <ToastContainer />
    </div>
  );
}
