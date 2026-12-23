import { useState } from 'react';
import { SystemRadar, useSystemPulse } from '../components/radar';

/**
 * Ambient live-system HUD for the terminal cockpit. Uses the SHARED SystemRadar
 * component (same one the workbench cockpit mounts) fed by the self-contained
 * useSystemPulse hook, so it reflects new pipelines / changed health / fresh
 * drift on its own and degrades honestly when the gateway is unreachable — it
 * never throws into the terminal render tree.
 *
 * Lazy-loaded by TerminalWorkspace, so the mocked workspace unit test (which
 * renders synchronously) never evaluates the pulse hook.
 */
export default function TerminalRadarRail() {
  // Closed at first: open, it covers the panel below it. The line stays true meanwhile, on a slower poll.
  const [open, setOpen] = useState(false);
  const model = useSystemPulse(open ? 10_000 : 60_000);
  const down = model.services.filter((s) => s.up === false).length;
  const drifting = model.sources.filter((s) => s.severity !== 'none').length;

  return (
    <div className="terminal-radar-hud" data-testid="terminal-radar-hud" data-open={open}>
      <button
        className="terminal-radar-toggle"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        title={open ? 'Collapse system radar' : 'Expand system radar'}
      >
        <span
          className="terminal-radar-dot"
          style={{
            background:
              model.gatewayUp === false || down > 0
                ? 'var(--danger)'
                : model.gatewayUp
                  ? 'var(--accent)'
                  : 'var(--text-tertiary)',
          }}
        />
        <span className="terminal-radar-label">SYSTEM RADAR</span>
        <span className="terminal-radar-meta">
          {model.gatewayUp === null ? 'checking'
            : !model.gatewayUp ? 'offline'
            : model.services.length > 0 ? `${model.services.length} services` : 'services unknown'}
          {down > 0 ? ` · ${down} not healthy` : ''}
          {drifting > 0 ? ` · ${drifting} drifting` : ''}
        </span>
        <span className="terminal-radar-caret">{open ? '▾' : '▸'}</span>
      </button>
      {open && (
        <div className="terminal-radar-body">
          <SystemRadar model={model} size={232} />
        </div>
      )}
    </div>
  );
}
