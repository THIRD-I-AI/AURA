/* Live System Radar hero — Workbench.tsx builds `radarModel` from polled
   health/pipelines/healing state; this renders the radar + legend. */
import { cn } from '../../lib/cn';
import { SystemRadar } from '../../components/radar';
import type { SystemRadarModel } from '../../components/radar';

type Props = {
  radarModel: SystemRadarModel;
  gatewayUp: boolean | null;
  onServiceClick: (id: string) => void;
};

export function LiveRadarPanel({ radarModel, gatewayUp, onServiceClick }: Props) {
  return (
    <div className="aw-panel grid grid-cols-1 gap-0 sm:grid-cols-[minmax(0,260px)_1fr]" data-testid="wb-radar">
      <div className="flex items-center justify-center border-b border-[var(--hair)] p-2 sm:border-r sm:border-b-0">
        <SystemRadar model={radarModel} size={240} onServiceClick={onServiceClick} />
      </div>
      <div className="flex flex-col min-w-0">
        <div className="aw-panel-head" style={{ padding: '14px 18px' }}>
          <span className={cn('w-1.5 h-1.5 rounded-full', gatewayUp && 'animate-[awpulse_2.4s_infinite]')} style={{ background: gatewayUp === false ? 'var(--danger)' : gatewayUp ? 'var(--accent)' : 'var(--text3)' }} />
          <div className="text-base font-semibold">Live System Radar</div>
          <div className="flex-1" />
          <div className="text-2xs text-[var(--text3)]">{radarModel.services.length} services · {radarModel.sources.length} sources</div>
        </div>
        <div className="flex flex-1 flex-col gap-3 px-[18px] py-4">
          <div className="text-sm text-[var(--text2)] leading-[1.7]">
            {gatewayUp === false
              ? 'The gateway is not answering, so nothing here can be checked right now.'
              : radarModel.services.length === 0
                ? 'Waiting for the first health report.'
                : 'Each dot is a backend service, and each point on the rim is a streaming source. A ring pulses when a source drifts, and an arc follows its repair.'}
          </div>
          <ul className="m-0 flex list-none flex-wrap gap-x-6 gap-y-1.5 p-0 text-sm" data-testid="wb-radar-services">
            {radarModel.services.map((service) => (
              <li key={service.id} className="flex items-center gap-1.5">
                <span className="size-2 rounded-full" style={{ background: service.up === false ? 'var(--danger)' : service.up ? 'var(--accent)' : 'var(--text3)' }} />
                {service.id}
                <span className="text-[var(--text3)]">{service.up === false ? 'not healthy' : service.up ? 'healthy' : 'unknown'}</span>
              </li>
            ))}
          </ul>
          <div className="mt-auto flex flex-wrap gap-y-2 gap-x-4 text-2xs text-[var(--text3)]">
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full" style={{ border: '1.4px solid var(--accent)' }} />healthy</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full" style={{ border: '1.4px solid var(--danger)' }} />not healthy</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full" style={{ border: '1.4px solid var(--text3)' }} />unknown</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full bg-[var(--warn)]" />drift</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full bg-[var(--danger)]" />critical</span>
          </div>
        </div>
      </div>
    </div>
  );
}
